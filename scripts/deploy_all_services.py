#!/usr/bin/env python3
"""
Deployment Execution Script for Mobile Banking Promo-Repo

This script executes deployments across all services using the consolidated
deployment.yaml with rollback capability, logging, and status verification.

Features:
- Reads consolidated deployment.yaml and orchestrates deployments
- Executes helm upgrade --install for each service
- Handles deployment phases and dependencies
- Provides automatic rollback on failure
- Integrates with Jenkins pipelines
- Supports image promotion from Quay registry
- Comprehensive logging and status reporting
- Health check verification after deployment
- Parallel deployment within phases

Usage:
    python deploy_all_services.py --environment prod --deployment-file ./environments/prod/deployment.yaml
    python deploy_all_services.py --environment dev --dry-run
    python deploy_all_services.py --environment sit --services user-service,account-service
    python deploy_all_services.py --environment uat --rollback-to 2025.12.19.001
"""

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import requests
import yaml

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler('deploy_all_services.log')
    ]
)
logger = logging.getLogger('DeployAllServices')


class DeploymentStatus(Enum):
    """Deployment status enumeration."""
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    SUCCESS = "success"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"
    SKIPPED = "skipped"


@dataclass
class ServiceDeploymentState:
    """Tracks the deployment state of a single service."""
    name: str
    status: DeploymentStatus = DeploymentStatus.PENDING
    helm_release: str = ""
    previous_revision: int = 0
    current_revision: int = 0
    image_tag: str = ""
    image_digest: str = ""
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    error_message: str = ""
    health_check_passed: bool = False
    rollback_attempted: bool = False
    rollback_success: bool = False


@dataclass
class DeploymentJournal:
    """Records the full deployment history for rollback purposes."""
    deployment_id: str
    environment: str
    namespace: str
    started_at: datetime
    completed_at: Optional[datetime] = None
    status: DeploymentStatus = DeploymentStatus.PENDING
    services: Dict[str, ServiceDeploymentState] = field(default_factory=dict)
    phases_completed: List[str] = field(default_factory=list)
    total_services: int = 0
    successful_services: int = 0
    failed_services: int = 0
    rolled_back_services: int = 0
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for serialization."""
        return {
            'deploymentId': self.deployment_id,
            'environment': self.environment,
            'namespace': self.namespace,
            'startedAt': self.started_at.isoformat(),
            'completedAt': self.completed_at.isoformat() if self.completed_at else None,
            'status': self.status.value,
            'phasesCompleted': self.phases_completed,
            'totalServices': self.total_services,
            'successfulServices': self.successful_services,
            'failedServices': self.failed_services,
            'rolledBackServices': self.rolled_back_services,
            'services': {
                name: {
                    'status': state.status.value,
                    'helmRelease': state.helm_release,
                    'previousRevision': state.previous_revision,
                    'currentRevision': state.current_revision,
                    'imageTag': state.image_tag,
                    'startTime': state.start_time.isoformat() if state.start_time else None,
                    'endTime': state.end_time.isoformat() if state.end_time else None,
                    'errorMessage': state.error_message,
                    'healthCheckPassed': state.health_check_passed
                }
                for name, state in self.services.items()
            }
        }


class HelmOperations:
    """Handles Helm operations for deployments."""
    
    def __init__(self, kubeconfig: Optional[str] = None, helm_binary: str = "helm"):
        self.kubeconfig = kubeconfig or os.environ.get('KUBECONFIG')
        self.helm_binary = helm_binary
        self._validate_helm()
    
    def _validate_helm(self):
        """Validate Helm is available and configured."""
        try:
            result = subprocess.run(
                [self.helm_binary, "version", "--short"],
                capture_output=True,
                text=True,
                timeout=30
            )
            if result.returncode != 0:
                raise RuntimeError(f"Helm validation failed: {result.stderr}")
            logger.info(f"Helm version: {result.stdout.strip()}")
        except FileNotFoundError:
            raise RuntimeError(f"Helm binary not found: {self.helm_binary}")
    
    def _build_env(self) -> Dict[str, str]:
        """Build environment variables for Helm commands."""
        env = os.environ.copy()
        if self.kubeconfig:
            env['KUBECONFIG'] = self.kubeconfig
        return env
    
    def get_release_info(self, release_name: str, namespace: str) -> Optional[Dict[str, Any]]:
        """Get information about an existing Helm release."""
        try:
            result = subprocess.run(
                [
                    self.helm_binary, "status", release_name,
                    "--namespace", namespace,
                    "--output", "json"
                ],
                capture_output=True,
                text=True,
                timeout=60,
                env=self._build_env()
            )
            
            if result.returncode == 0:
                return json.loads(result.stdout)
            return None
        except Exception as e:
            logger.warning(f"Could not get release info for {release_name}: {e}")
            return None
    
    def get_release_revision(self, release_name: str, namespace: str) -> int:
        """Get the current revision number of a release."""
        info = self.get_release_info(release_name, namespace)
        if info:
            return info.get('version', 0)
        return 0
    
    def upgrade_install(
        self,
        release_name: str,
        chart_path: str,
        namespace: str,
        values_files: List[str],
        set_values: Dict[str, str],
        atomic: bool = True,
        wait: bool = True,
        timeout: str = "600s",
        dry_run: bool = False
    ) -> Tuple[bool, str, int]:
        """
        Execute helm upgrade --install command.
        
        Returns:
            Tuple of (success, output/error message, new revision number)
        """
        cmd = [
            self.helm_binary, "upgrade", "--install", release_name, chart_path,
            "--namespace", namespace,
            "--create-namespace",
            "--timeout", timeout
        ]
        
        for values_file in values_files:
            if Path(values_file).exists():
                cmd.extend(["--values", values_file])
            else:
                logger.warning(f"Values file not found: {values_file}")
        
        for key, value in set_values.items():
            cmd.extend(["--set", f"{key}={value}"])
        
        if atomic:
            cmd.append("--atomic")
        
        if wait:
            cmd.append("--wait")
        
        if dry_run:
            cmd.append("--dry-run")
        
        logger.info(f"Executing: {' '.join(cmd)}")
        
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=int(timeout.rstrip('s')) + 60,
                env=self._build_env()
            )
            
            if result.returncode == 0:
                new_revision = self.get_release_revision(release_name, namespace)
                return True, result.stdout, new_revision
            else:
                return False, result.stderr, 0
                
        except subprocess.TimeoutExpired:
            return False, "Helm command timed out", 0
        except Exception as e:
            return False, str(e), 0
    
    def rollback(
        self,
        release_name: str,
        namespace: str,
        revision: int,
        wait: bool = True,
        timeout: str = "300s"
    ) -> Tuple[bool, str]:
        """
        Rollback a Helm release to a specific revision.
        
        Returns:
            Tuple of (success, output/error message)
        """
        cmd = [
            self.helm_binary, "rollback", release_name, str(revision),
            "--namespace", namespace,
            "--timeout", timeout
        ]
        
        if wait:
            cmd.append("--wait")
        
        logger.info(f"Rolling back {release_name} to revision {revision}")
        
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=int(timeout.rstrip('s')) + 60,
                env=self._build_env()
            )
            
            if result.returncode == 0:
                return True, result.stdout
            else:
                return False, result.stderr
                
        except subprocess.TimeoutExpired:
            return False, "Rollback timed out"
        except Exception as e:
            return False, str(e)
    
    def uninstall(self, release_name: str, namespace: str) -> Tuple[bool, str]:
        """Uninstall a Helm release."""
        cmd = [
            self.helm_binary, "uninstall", release_name,
            "--namespace", namespace
        ]
        
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=120,
                env=self._build_env()
            )
            
            if result.returncode == 0:
                return True, result.stdout
            else:
                return False, result.stderr
                
        except Exception as e:
            return False, str(e)
    
    def lint(self, chart_path: str, values_files: List[str]) -> Tuple[bool, str]:
        """Lint a Helm chart."""
        cmd = [self.helm_binary, "lint", chart_path]
        
        for values_file in values_files:
            if Path(values_file).exists():
                cmd.extend(["--values", values_file])
        
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=60,
                env=self._build_env()
            )
            
            return result.returncode == 0, result.stdout + result.stderr
            
        except Exception as e:
            return False, str(e)


class KubernetesOperations:
    """Handles Kubernetes operations for health checks and verification."""
    
    def __init__(self, kubeconfig: Optional[str] = None, kubectl_binary: str = "kubectl"):
        self.kubeconfig = kubeconfig or os.environ.get('KUBECONFIG')
        self.kubectl_binary = kubectl_binary
    
    def _build_env(self) -> Dict[str, str]:
        """Build environment variables for kubectl commands."""
        env = os.environ.copy()
        if self.kubeconfig:
            env['KUBECONFIG'] = self.kubeconfig
        return env
    
    def wait_for_rollout(
        self,
        deployment_name: str,
        namespace: str,
        timeout: str = "300s"
    ) -> Tuple[bool, str]:
        """Wait for a deployment rollout to complete."""
        cmd = [
            self.kubectl_binary, "rollout", "status",
            f"deployment/{deployment_name}",
            "--namespace", namespace,
            f"--timeout={timeout}"
        ]
        
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=int(timeout.rstrip('s')) + 30,
                env=self._build_env()
            )
            
            return result.returncode == 0, result.stdout + result.stderr
            
        except subprocess.TimeoutExpired:
            return False, "Rollout status check timed out"
        except Exception as e:
            return False, str(e)
    
    def get_pod_status(self, label_selector: str, namespace: str) -> List[Dict[str, Any]]:
        """Get status of pods matching a label selector."""
        cmd = [
            self.kubectl_binary, "get", "pods",
            "--selector", label_selector,
            "--namespace", namespace,
            "--output", "json"
        ]
        
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=60,
                env=self._build_env()
            )
            
            if result.returncode == 0:
                data = json.loads(result.stdout)
                return data.get('items', [])
            return []
            
        except Exception as e:
            logger.warning(f"Could not get pod status: {e}")
            return []
    
    def check_service_health(
        self,
        service_name: str,
        namespace: str,
        endpoint: str,
        port: int,
        timeout: int = 30
    ) -> Tuple[bool, str]:
        """Check health of a service via port-forward."""
        cmd = [
            self.kubectl_binary, "exec", "-it",
            f"deploy/{service_name}",
            "--namespace", namespace,
            "--",
            "curl", "-sf", f"http://localhost:{port}{endpoint}"
        ]
        
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=self._build_env()
            )
            
            return result.returncode == 0, result.stdout
            
        except subprocess.TimeoutExpired:
            return False, "Health check timed out"
        except Exception as e:
            return False, str(e)
    
    def get_service_endpoint(self, service_name: str, namespace: str) -> Optional[str]:
        """Get the endpoint URL for a service."""
        cmd = [
            self.kubectl_binary, "get", "service", service_name,
            "--namespace", namespace,
            "--output", "jsonpath={.status.loadBalancer.ingress[0].ip}"
        ]
        
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30,
                env=self._build_env()
            )
            
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
            return None
            
        except Exception:
            return None


class NotificationManager:
    """Handles deployment notifications."""
    
    def __init__(self, slack_webhook: Optional[str] = None, email_config: Optional[Dict] = None):
        self.slack_webhook = slack_webhook or os.environ.get('SLACK_WEBHOOK_URL')
        self.email_config = email_config
    
    def send_slack_notification(
        self,
        message: str,
        channel: str,
        color: str = "good",
        attachments: Optional[List[Dict]] = None
    ) -> bool:
        """Send a Slack notification."""
        if not self.slack_webhook:
            logger.warning("Slack webhook not configured")
            return False
        
        payload = {
            "channel": channel,
            "attachments": attachments or [{
                "color": color,
                "text": message,
                "ts": int(time.time())
            }]
        }
        
        try:
            response = requests.post(
                self.slack_webhook,
                json=payload,
                timeout=30
            )
            return response.status_code == 200
        except Exception as e:
            logger.error(f"Failed to send Slack notification: {e}")
            return False
    
    def notify_deployment_started(self, environment: str, services_count: int):
        """Send notification that deployment has started."""
        message = f"Deployment started for {environment} environment with {services_count} services"
        self.send_slack_notification(message, f"#{environment}-deployments", "warning")
    
    def notify_deployment_completed(
        self,
        environment: str,
        success: bool,
        successful: int,
        failed: int,
        duration: float
    ):
        """Send notification that deployment has completed."""
        status = "SUCCESS" if success else "FAILED"
        color = "good" if success else "danger"
        message = (
            f"Deployment {status} for {environment}\n"
            f"Services: {successful} successful, {failed} failed\n"
            f"Duration: {duration:.2f}s"
        )
        self.send_slack_notification(message, f"#{environment}-deployments", color)
    
    def notify_rollback(self, environment: str, service_name: str, reason: str):
        """Send notification about a rollback."""
        message = f"ROLLBACK: {service_name} in {environment} - {reason}"
        self.send_slack_notification(message, f"#{environment}-deployments", "danger")


class DeploymentOrchestrator:
    """Main deployment orchestration class."""
    
    def __init__(
        self,
        environment: str,
        deployment_file: str,
        apps_dir: str,
        kubeconfig: Optional[str] = None,
        dry_run: bool = False,
        parallel_workers: int = 5,
        auto_rollback: bool = True,
        skip_health_checks: bool = False
    ):
        self.environment = environment
        self.deployment_file = Path(deployment_file)
        self.apps_dir = Path(apps_dir)
        self.dry_run = dry_run
        self.parallel_workers = parallel_workers
        self.auto_rollback = auto_rollback
        self.skip_health_checks = skip_health_checks
        
        self.helm = HelmOperations(kubeconfig)
        self.k8s = KubernetesOperations(kubeconfig)
        self.notifications = NotificationManager()
        
        self.deployment_manifest: Dict[str, Any] = {}
        self.journal: Optional[DeploymentJournal] = None
        self.stop_requested = False
        
        signal.signal(signal.SIGINT, self._handle_interrupt)
        signal.signal(signal.SIGTERM, self._handle_interrupt)
    
    def _handle_interrupt(self, signum, frame):
        """Handle interrupt signals gracefully."""
        logger.warning("Interrupt received, stopping deployment...")
        self.stop_requested = True
    
    def load_deployment_manifest(self) -> bool:
        """Load the deployment manifest file."""
        if not self.deployment_file.exists():
            logger.error(f"Deployment file not found: {self.deployment_file}")
            return False
        
        try:
            with open(self.deployment_file, 'r') as f:
                self.deployment_manifest = yaml.safe_load(f)
            
            if self.deployment_manifest.get('kind') != 'DeploymentManifest':
                logger.error("Invalid deployment manifest format")
                return False
            
            logger.info(f"Loaded deployment manifest: {self.deployment_manifest['metadata']['name']}")
            return True
            
        except yaml.YAMLError as e:
            logger.error(f"Failed to parse deployment manifest: {e}")
            return False
    
    def validate_deployment(self) -> Tuple[bool, List[str]]:
        """Validate the deployment manifest and prerequisites."""
        errors = []
        
        spec = self.deployment_manifest.get('spec', {})
        services = spec.get('services', [])
        validation = spec.get('validation', {})
        
        if validation.get('requireAllServices', False):
            min_services = validation.get('minimumServices', 0)
            if len(services) < min_services:
                errors.append(f"Expected at least {min_services} services, found {len(services)}")
        
        required_services = validation.get('requiredServices', [])
        service_names = {s['name'] for s in services}
        missing = set(required_services) - service_names
        if missing:
            errors.append(f"Missing required services: {', '.join(missing)}")
        
        for service in services:
            service_name = service['name']
            values_files = service.get('values', [])
            
            for values_file in values_files:
                full_path = self.apps_dir.parent / values_file
                if not full_path.exists():
                    errors.append(f"{service_name}: Values file not found: {values_file}")
        
        image_validation = validation.get('imageValidation', {})
        if image_validation.get('requireDigest', False):
            for service in services:
                if not service.get('image', {}).get('digest'):
                    errors.append(f"{service['name']}: Image digest required but not provided")
        
        return len(errors) == 0, errors
    
    def initialize_journal(self) -> DeploymentJournal:
        """Initialize the deployment journal."""
        deployment_id = datetime.utcnow().strftime('%Y%m%d%H%M%S')
        namespace = self.deployment_manifest['metadata']['namespace']
        services = self.deployment_manifest['spec']['services']
        
        journal = DeploymentJournal(
            deployment_id=deployment_id,
            environment=self.environment,
            namespace=namespace,
            started_at=datetime.utcnow(),
            total_services=len(services)
        )
        
        for service in services:
            service_name = service['name']
            journal.services[service_name] = ServiceDeploymentState(
                name=service_name,
                image_tag=service.get('image', {}).get('tag', ''),
                image_digest=service.get('image', {}).get('digest', '')
            )
        
        return journal
    
    def save_journal(self, journal: DeploymentJournal, output_dir: Path):
        """Save the deployment journal to disk."""
        journal_file = output_dir / f"deployment-journal-{journal.deployment_id}.yaml"
        
        with open(journal_file, 'w') as f:
            yaml.dump(journal.to_dict(), f, default_flow_style=False)
        
        logger.info(f"Saved deployment journal to {journal_file}")
    
    def deploy_service(
        self,
        service_config: Dict[str, Any],
        namespace: str,
        global_config: Dict[str, Any]
    ) -> ServiceDeploymentState:
        """Deploy a single service."""
        service_name = service_config['name']
        state = self.journal.services[service_name]
        
        if not service_config.get('enabled', True):
            state.status = DeploymentStatus.SKIPPED
            logger.info(f"Skipping disabled service: {service_name}")
            return state
        
        state.status = DeploymentStatus.IN_PROGRESS
        state.start_time = datetime.utcnow()
        state.helm_release = service_name
        
        logger.info(f"Deploying service: {service_name}")
        
        state.previous_revision = self.helm.get_release_revision(service_name, namespace)
        
        chart_config = service_config.get('chart', {})
        chart_path = chart_config.get('repository', '')
        
        if chart_path.startswith('git::'):
            chart_path = self._resolve_git_chart(chart_path, service_name)
            if not chart_path:
                state.status = DeploymentStatus.FAILED
                state.error_message = "Failed to resolve chart from git"
                state.end_time = datetime.utcnow()
                return state
        
        values_files = []
        for values_file in service_config.get('values', []):
            full_path = self.apps_dir.parent / values_file
            if full_path.exists():
                values_files.append(str(full_path))
        
        set_values = {}
        image_config = service_config.get('image', {})
        if image_config.get('tag'):
            set_values['image.tag'] = image_config['tag']
        if image_config.get('digest'):
            set_values['image.digest'] = image_config['digest']
        if image_config.get('repository'):
            set_values['image.repository'] = image_config['repository']
        
        timeout = global_config.get('timeout', '600s')
        atomic = global_config.get('atomic', True)
        wait = global_config.get('wait', True)
        
        success, output, new_revision = self.helm.upgrade_install(
            release_name=service_name,
            chart_path=chart_path,
            namespace=namespace,
            values_files=values_files,
            set_values=set_values,
            atomic=atomic,
            wait=wait,
            timeout=timeout,
            dry_run=self.dry_run
        )
        
        if success:
            state.current_revision = new_revision
            
            if not self.skip_health_checks and not self.dry_run:
                health_config = service_config.get('healthCheck', {})
                health_success, health_msg = self._verify_health(
                    service_name,
                    namespace,
                    health_config.get('endpoint', '/health'),
                    health_config.get('port', 8080),
                    health_config.get('timeout', '30s')
                )
                state.health_check_passed = health_success
                
                if not health_success:
                    logger.warning(f"Health check failed for {service_name}: {health_msg}")
                    if self.auto_rollback and state.previous_revision > 0:
                        self._rollback_service(state, namespace)
            else:
                state.health_check_passed = True
            
            if state.status != DeploymentStatus.ROLLED_BACK:
                state.status = DeploymentStatus.SUCCESS
                logger.info(f"Successfully deployed {service_name} (revision {new_revision})")
        else:
            state.status = DeploymentStatus.FAILED
            state.error_message = output
            logger.error(f"Failed to deploy {service_name}: {output}")
            
            if self.auto_rollback and state.previous_revision > 0:
                self._rollback_service(state, namespace)
        
        state.end_time = datetime.utcnow()
        return state
    
    def _resolve_git_chart(self, chart_url: str, service_name: str) -> Optional[str]:
        """Resolve a chart from a git URL."""
        local_chart_path = self.apps_dir / service_name / 'chart'
        if local_chart_path.exists():
            return str(local_chart_path)
        
        logger.warning(f"Git chart resolution not implemented, using local path for {service_name}")
        return None
    
    def _verify_health(
        self,
        service_name: str,
        namespace: str,
        endpoint: str,
        port: int,
        timeout: str
    ) -> Tuple[bool, str]:
        """Verify service health after deployment."""
        timeout_seconds = int(timeout.rstrip('s'))
        max_attempts = 3
        
        for attempt in range(max_attempts):
            success, message = self.k8s.check_service_health(
                service_name,
                namespace,
                endpoint,
                port,
                timeout_seconds
            )
            
            if success:
                return True, "Health check passed"
            
            if attempt < max_attempts - 1:
                logger.info(f"Health check attempt {attempt + 1} failed, retrying...")
                time.sleep(10)
        
        return False, f"Health check failed after {max_attempts} attempts"
    
    def _rollback_service(self, state: ServiceDeploymentState, namespace: str):
        """Rollback a service to its previous revision."""
        logger.warning(f"Rolling back {state.name} to revision {state.previous_revision}")
        state.rollback_attempted = True
        
        success, message = self.helm.rollback(
            state.name,
            namespace,
            state.previous_revision
        )
        
        if success:
            state.rollback_success = True
            state.status = DeploymentStatus.ROLLED_BACK
            logger.info(f"Successfully rolled back {state.name}")
            self.notifications.notify_rollback(
                self.environment,
                state.name,
                state.error_message or "Health check failed"
            )
        else:
            logger.error(f"Failed to rollback {state.name}: {message}")
    
    def deploy_phase(
        self,
        phase: Dict[str, Any],
        namespace: str,
        global_config: Dict[str, Any]
    ) -> Tuple[int, int]:
        """Deploy all services in a phase."""
        phase_name = phase['name']
        services_in_phase = phase.get('services', [])
        parallel = phase.get('parallel', True)
        max_parallel = phase.get('maxParallel', self.parallel_workers)
        
        logger.info(f"Starting phase: {phase_name} ({len(services_in_phase)} services)")
        
        service_configs = {}
        for service_ref in services_in_phase:
            service_name = service_ref['name']
            for svc in self.deployment_manifest['spec']['services']:
                if svc['name'] == service_name:
                    service_configs[service_name] = svc
                    break
        
        successful = 0
        failed = 0
        
        if parallel and len(service_configs) > 1:
            with ThreadPoolExecutor(max_workers=max_parallel) as executor:
                futures = {
                    executor.submit(
                        self.deploy_service,
                        config,
                        namespace,
                        global_config
                    ): name
                    for name, config in service_configs.items()
                }
                
                for future in as_completed(futures):
                    if self.stop_requested:
                        break
                    
                    service_name = futures[future]
                    try:
                        state = future.result()
                        if state.status == DeploymentStatus.SUCCESS:
                            successful += 1
                        elif state.status == DeploymentStatus.FAILED:
                            failed += 1
                    except Exception as e:
                        logger.error(f"Error deploying {service_name}: {e}")
                        failed += 1
        else:
            for service_name, config in service_configs.items():
                if self.stop_requested:
                    break
                
                state = self.deploy_service(config, namespace, global_config)
                if state.status == DeploymentStatus.SUCCESS:
                    successful += 1
                elif state.status == DeploymentStatus.FAILED:
                    failed += 1
        
        logger.info(f"Phase {phase_name} completed: {successful} successful, {failed} failed")
        return successful, failed
    
    def deploy_all(self, service_filter: Optional[List[str]] = None) -> DeploymentJournal:
        """Execute the full deployment."""
        if not self.load_deployment_manifest():
            raise RuntimeError("Failed to load deployment manifest")
        
        is_valid, errors = self.validate_deployment()
        if not is_valid:
            logger.error("Deployment validation failed:")
            for error in errors:
                logger.error(f"  - {error}")
            raise RuntimeError("Deployment validation failed")
        
        self.journal = self.initialize_journal()
        
        namespace = self.deployment_manifest['metadata']['namespace']
        global_config = self.deployment_manifest['spec'].get('global', {})
        phases = self.deployment_manifest['spec'].get('phases', [])
        
        if service_filter:
            filtered_services = [
                s for s in self.deployment_manifest['spec']['services']
                if s['name'] in service_filter
            ]
            self.deployment_manifest['spec']['services'] = filtered_services
            
            phases = [{
                'name': 'filtered',
                'parallel': True,
                'services': [{'name': s['name']} for s in filtered_services]
            }]
        
        self.notifications.notify_deployment_started(
            self.environment,
            len(self.deployment_manifest['spec']['services'])
        )
        
        total_successful = 0
        total_failed = 0
        
        for phase in phases:
            if self.stop_requested:
                logger.warning("Deployment stopped by user request")
                break
            
            successful, failed = self.deploy_phase(phase, namespace, global_config)
            total_successful += successful
            total_failed += failed
            
            self.journal.phases_completed.append(phase['name'])
            
            if failed > 0 and not self.auto_rollback:
                logger.error(f"Phase {phase['name']} had failures, stopping deployment")
                break
        
        self.journal.completed_at = datetime.utcnow()
        self.journal.successful_services = total_successful
        self.journal.failed_services = total_failed
        self.journal.rolled_back_services = sum(
            1 for s in self.journal.services.values()
            if s.status == DeploymentStatus.ROLLED_BACK
        )
        
        if total_failed == 0:
            self.journal.status = DeploymentStatus.SUCCESS
        else:
            self.journal.status = DeploymentStatus.FAILED
        
        duration = (self.journal.completed_at - self.journal.started_at).total_seconds()
        
        self.notifications.notify_deployment_completed(
            self.environment,
            total_failed == 0,
            total_successful,
            total_failed,
            duration
        )
        
        self.save_journal(self.journal, self.apps_dir.parent)
        
        return self.journal
    
    def rollback_deployment(self, target_version: str) -> bool:
        """Rollback all services to a specific deployment version."""
        journal_pattern = f"deployment-journal-{target_version}*.yaml"
        journal_files = list(self.apps_dir.parent.glob(journal_pattern))
        
        if not journal_files:
            logger.error(f"No deployment journal found for version {target_version}")
            return False
        
        journal_file = journal_files[0]
        
        with open(journal_file, 'r') as f:
            journal_data = yaml.safe_load(f)
        
        namespace = journal_data['namespace']
        services = journal_data.get('services', {})
        
        logger.info(f"Rolling back to deployment {target_version}")
        
        success_count = 0
        fail_count = 0
        
        for service_name, service_data in services.items():
            previous_revision = service_data.get('previousRevision', 0)
            
            if previous_revision > 0:
                success, message = self.helm.rollback(
                    service_name,
                    namespace,
                    previous_revision
                )
                
                if success:
                    success_count += 1
                    logger.info(f"Rolled back {service_name} to revision {previous_revision}")
                else:
                    fail_count += 1
                    logger.error(f"Failed to rollback {service_name}: {message}")
        
        logger.info(f"Rollback completed: {success_count} successful, {fail_count} failed")
        return fail_count == 0


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description='Deploy All Services for Mobile Banking Promo-Repo',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s --environment prod --deployment-file ./environments/prod/deployment.yaml
  %(prog)s --environment dev --dry-run
  %(prog)s --environment sit --services user-service,account-service
  %(prog)s --environment uat --rollback-to 20251220100000
        """
    )
    
    parser.add_argument(
        '--environment', '-e',
        required=True,
        choices=['dev', 'sit', 'uat', 'prod', 'dr'],
        help='Target environment'
    )
    
    parser.add_argument(
        '--deployment-file', '-d',
        help='Path to deployment.yaml file'
    )
    
    parser.add_argument(
        '--apps-dir', '-a',
        help='Path to apps directory'
    )
    
    parser.add_argument(
        '--services', '-s',
        help='Comma-separated list of services to deploy (default: all)'
    )
    
    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Perform a dry run without actual deployment'
    )
    
    parser.add_argument(
        '--no-rollback',
        action='store_true',
        help='Disable automatic rollback on failure'
    )
    
    parser.add_argument(
        '--skip-health-checks',
        action='store_true',
        help='Skip health checks after deployment'
    )
    
    parser.add_argument(
        '--parallel-workers', '-w',
        type=int,
        default=5,
        help='Number of parallel workers for deployment'
    )
    
    parser.add_argument(
        '--kubeconfig', '-k',
        help='Path to kubeconfig file'
    )
    
    parser.add_argument(
        '--rollback-to', '-r',
        help='Rollback to a specific deployment version'
    )
    
    parser.add_argument(
        '--json-output',
        action='store_true',
        help='Output results in JSON format'
    )
    
    args = parser.parse_args()
    
    deployment_file = args.deployment_file or f'./environments/{args.environment}/deployment.yaml'
    apps_dir = args.apps_dir or f'./environments/{args.environment}/apps'
    
    orchestrator = DeploymentOrchestrator(
        environment=args.environment,
        deployment_file=deployment_file,
        apps_dir=apps_dir,
        kubeconfig=args.kubeconfig,
        dry_run=args.dry_run,
        parallel_workers=args.parallel_workers,
        auto_rollback=not args.no_rollback,
        skip_health_checks=args.skip_health_checks
    )
    
    if args.rollback_to:
        success = orchestrator.rollback_deployment(args.rollback_to)
        return 0 if success else 1
    
    service_filter = None
    if args.services:
        service_filter = [s.strip() for s in args.services.split(',')]
    
    try:
        journal = orchestrator.deploy_all(service_filter)
        
        if args.json_output:
            print(json.dumps(journal.to_dict(), indent=2))
        else:
            print(f"\n{'='*60}")
            print(f"Deployment {'Completed' if journal.status == DeploymentStatus.SUCCESS else 'Failed'}")
            print(f"{'='*60}")
            print(f"Environment: {journal.environment}")
            print(f"Namespace: {journal.namespace}")
            print(f"Deployment ID: {journal.deployment_id}")
            print(f"Total Services: {journal.total_services}")
            print(f"Successful: {journal.successful_services}")
            print(f"Failed: {journal.failed_services}")
            print(f"Rolled Back: {journal.rolled_back_services}")
            
            duration = (journal.completed_at - journal.started_at).total_seconds()
            print(f"Duration: {duration:.2f}s")
            
            if journal.failed_services > 0:
                print("\nFailed Services:")
                for name, state in journal.services.items():
                    if state.status == DeploymentStatus.FAILED:
                        print(f"  - {name}: {state.error_message}")
            
            if journal.rolled_back_services > 0:
                print("\nRolled Back Services:")
                for name, state in journal.services.items():
                    if state.status == DeploymentStatus.ROLLED_BACK:
                        print(f"  - {name}")
        
        return 0 if journal.status == DeploymentStatus.SUCCESS else 1
        
    except Exception as e:
        logger.exception("Deployment failed with exception")
        if args.json_output:
            print(json.dumps({'error': str(e)}, indent=2))
        else:
            print(f"\nDeployment failed: {e}")
        return 1


if __name__ == '__main__':
    sys.exit(main())
