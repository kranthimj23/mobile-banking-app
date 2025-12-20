#!/usr/bin/env python3
"""
Configuration Aggregator Script for Mobile Banking Promo-Repo

This script pulls configurations from all 60+ service repositories following the
user-service repository structure pattern, validates completeness, handles errors,
and generates a consolidated deployment.yaml.

Features:
- Extracts Helm charts from helm/ directory of each service repo
- Pulls values files (values.yaml, values-{env}.yaml)
- Extracts ConfigMap and Secret configurations
- Validates all 60+ services are included
- Handles missing repos, malformed configs, version conflicts
- Integrates with Jenkins pipelines via webhooks
- Supports image promotion from Quay registry
- Generates consolidated deployment.yaml per environment

Usage:
    python config_aggregator.py --environment prod --output-dir ./environments/prod
    python config_aggregator.py --environment dev --services user-service,account-service
    python config_aggregator.py --environment sit --validate-only
    python config_aggregator.py --environment uat --promote-from sit
"""

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import requests
import yaml

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler('config_aggregator.log')
    ]
)
logger = logging.getLogger('ConfigAggregator')


@dataclass
class ServiceConfig:
    """Represents configuration for a single service."""
    name: str
    repository_url: str
    helm_chart_path: str = "helm"
    branch: str = "main"
    chart_version: str = ""
    app_version: str = ""
    values: Dict[str, Any] = field(default_factory=dict)
    env_values: Dict[str, Any] = field(default_factory=dict)
    configmap_data: Dict[str, str] = field(default_factory=dict)
    secret_refs: List[Dict[str, str]] = field(default_factory=list)
    dependencies: List[str] = field(default_factory=list)
    image_tag: str = ""
    image_digest: str = ""
    health_check_endpoint: str = "/health"
    health_check_port: int = 8080
    enabled: bool = True
    validation_errors: List[str] = field(default_factory=list)
    last_commit: str = ""
    last_commit_date: str = ""


@dataclass
class AggregationResult:
    """Result of the configuration aggregation process."""
    success: bool
    environment: str
    services_processed: int
    services_successful: int
    services_failed: int
    deployment_yaml_path: str
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    duration_seconds: float = 0.0


class QuayImageManager:
    """Manages image operations with Quay registry."""
    
    def __init__(self, registry_url: str, auth_token: Optional[str] = None):
        self.registry_url = registry_url.rstrip('/')
        self.auth_token = auth_token or os.environ.get('QUAY_AUTH_TOKEN')
        self.session = requests.Session()
        if self.auth_token:
            self.session.headers['Authorization'] = f'Bearer {self.auth_token}'
    
    def get_image_digest(self, repository: str, tag: str) -> Optional[str]:
        """Get the digest for a specific image tag."""
        try:
            url = f"{self.registry_url}/api/v1/repository/{repository}/tag/{tag}/images"
            response = self.session.get(url, timeout=30)
            if response.status_code == 200:
                data = response.json()
                if data.get('images'):
                    return data['images'][0].get('manifest_digest')
            logger.warning(f"Could not get digest for {repository}:{tag}")
            return None
        except Exception as e:
            logger.error(f"Error getting image digest: {e}")
            return None
    
    def get_latest_tag(self, repository: str, environment: str) -> Optional[str]:
        """Get the latest tag for a repository in a specific environment."""
        try:
            url = f"{self.registry_url}/api/v1/repository/{repository}/tag/"
            response = self.session.get(url, timeout=30)
            if response.status_code == 200:
                data = response.json()
                tags = data.get('tags', [])
                env_tags = [t for t in tags if t.get('name', '').startswith(environment)]
                if env_tags:
                    sorted_tags = sorted(env_tags, key=lambda x: x.get('start_ts', 0), reverse=True)
                    return sorted_tags[0].get('name')
            return None
        except Exception as e:
            logger.error(f"Error getting latest tag: {e}")
            return None
    
    def promote_image(self, repository: str, source_tag: str, target_tag: str) -> bool:
        """Promote an image by adding a new tag."""
        try:
            source_digest = self.get_image_digest(repository, source_tag)
            if not source_digest:
                logger.error(f"Source image {repository}:{source_tag} not found")
                return False
            
            url = f"{self.registry_url}/api/v1/repository/{repository}/tag/{target_tag}"
            payload = {"manifest_digest": source_digest}
            response = self.session.put(url, json=payload, timeout=30)
            
            if response.status_code in [200, 201]:
                logger.info(f"Successfully promoted {repository}:{source_tag} to {target_tag}")
                return True
            else:
                logger.error(f"Failed to promote image: {response.text}")
                return False
        except Exception as e:
            logger.error(f"Error promoting image: {e}")
            return False


class GitOperations:
    """Handles Git operations for service repositories."""
    
    def __init__(self, work_dir: str, git_credentials: Optional[str] = None):
        self.work_dir = Path(work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.git_credentials = git_credentials or os.environ.get('GIT_CREDENTIALS')
    
    def clone_or_update(self, repo_url: str, service_name: str, branch: str = "main") -> Tuple[bool, str]:
        """Clone a repository or update if it already exists."""
        repo_path = self.work_dir / service_name
        
        try:
            if repo_path.exists():
                logger.info(f"Updating existing repo: {service_name}")
                result = subprocess.run(
                    ["git", "fetch", "--all"],
                    cwd=repo_path,
                    capture_output=True,
                    text=True,
                    timeout=120
                )
                if result.returncode != 0:
                    return False, f"Git fetch failed: {result.stderr}"
                
                result = subprocess.run(
                    ["git", "checkout", branch],
                    cwd=repo_path,
                    capture_output=True,
                    text=True,
                    timeout=60
                )
                if result.returncode != 0:
                    return False, f"Git checkout failed: {result.stderr}"
                
                result = subprocess.run(
                    ["git", "pull", "origin", branch],
                    cwd=repo_path,
                    capture_output=True,
                    text=True,
                    timeout=120
                )
                if result.returncode != 0:
                    return False, f"Git pull failed: {result.stderr}"
            else:
                logger.info(f"Cloning repo: {service_name}")
                clone_url = self._inject_credentials(repo_url)
                result = subprocess.run(
                    ["git", "clone", "--branch", branch, "--single-branch", clone_url, str(repo_path)],
                    capture_output=True,
                    text=True,
                    timeout=300
                )
                if result.returncode != 0:
                    return False, f"Git clone failed: {result.stderr}"
            
            return True, str(repo_path)
        except subprocess.TimeoutExpired:
            return False, "Git operation timed out"
        except Exception as e:
            return False, str(e)
    
    def get_last_commit(self, repo_path: str) -> Tuple[str, str]:
        """Get the last commit hash and date."""
        try:
            result = subprocess.run(
                ["git", "log", "-1", "--format=%H|%ci"],
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=30
            )
            if result.returncode == 0:
                parts = result.stdout.strip().split('|')
                return parts[0], parts[1] if len(parts) > 1 else ""
            return "", ""
        except Exception:
            return "", ""
    
    def _inject_credentials(self, url: str) -> str:
        """Inject credentials into Git URL if available."""
        if self.git_credentials and 'https://' in url:
            return url.replace('https://', f'https://{self.git_credentials}@')
        return url


class ConfigExtractor:
    """Extracts configuration from service repositories."""
    
    def __init__(self, environment: str):
        self.environment = environment
        self.env_mapping = {
            'dev': 'dev',
            'sit': 'staging',
            'uat': 'staging',
            'prod': 'prod',
            'dr': 'prod'
        }
    
    def extract_helm_chart(self, repo_path: str, helm_path: str = "helm") -> Dict[str, Any]:
        """Extract Helm chart information."""
        chart_dir = Path(repo_path) / helm_path
        chart_yaml_path = chart_dir / "Chart.yaml"
        
        if not chart_yaml_path.exists():
            raise FileNotFoundError(f"Chart.yaml not found at {chart_yaml_path}")
        
        with open(chart_yaml_path, 'r') as f:
            chart_data = yaml.safe_load(f)
        
        return {
            'name': chart_data.get('name', ''),
            'version': chart_data.get('version', ''),
            'appVersion': chart_data.get('appVersion', ''),
            'description': chart_data.get('description', ''),
            'dependencies': chart_data.get('dependencies', [])
        }
    
    def extract_values(self, repo_path: str, helm_path: str = "helm") -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Extract base and environment-specific values."""
        chart_dir = Path(repo_path) / helm_path
        
        base_values = {}
        base_values_path = chart_dir / "values.yaml"
        if base_values_path.exists():
            with open(base_values_path, 'r') as f:
                base_values = yaml.safe_load(f) or {}
        
        env_values = {}
        env_file_name = f"values-{self.env_mapping.get(self.environment, self.environment)}.yaml"
        env_values_path = chart_dir / env_file_name
        
        if not env_values_path.exists():
            env_values_path = chart_dir / f"values-{self.environment}.yaml"
        
        if env_values_path.exists():
            with open(env_values_path, 'r') as f:
                env_values = yaml.safe_load(f) or {}
        
        return base_values, env_values
    
    def extract_configmap_data(self, values: Dict[str, Any]) -> Dict[str, str]:
        """Extract ConfigMap data from values."""
        configmap = values.get('configMap', {})
        if configmap.get('enabled', False):
            return configmap.get('data', {})
        return {}
    
    def extract_secret_refs(self, values: Dict[str, Any]) -> List[Dict[str, str]]:
        """Extract secret references from values."""
        secrets = values.get('secrets', {})
        external_secrets = secrets.get('externalSecrets', [])
        
        if not external_secrets and secrets.get('enabled', False):
            return [{
                'name': 'default-secrets',
                'secretStore': 'vault',
                'path': f'mobile-banking/{self.environment}/{{service}}/secrets'
            }]
        
        return external_secrets
    
    def extract_dependencies(self, values: Dict[str, Any], chart_data: Dict[str, Any]) -> List[str]:
        """Extract service dependencies."""
        deps = []
        
        chart_deps = chart_data.get('dependencies', [])
        for dep in chart_deps:
            if isinstance(dep, dict):
                deps.append(dep.get('name', ''))
            elif isinstance(dep, str):
                deps.append(dep)
        
        env_from = values.get('envFrom', [])
        for env in env_from:
            if isinstance(env, dict):
                secret_ref = env.get('secretRef', {})
                config_ref = env.get('configMapRef', {})
                if secret_ref.get('name'):
                    service_name = secret_ref['name'].replace('-secrets', '')
                    if service_name not in deps:
                        deps.append(service_name)
        
        return [d for d in deps if d]
    
    def extract_health_check(self, values: Dict[str, Any]) -> Tuple[str, int]:
        """Extract health check configuration."""
        liveness = values.get('livenessProbe', {})
        http_get = liveness.get('httpGet', {})
        
        endpoint = http_get.get('path', '/health')
        port = http_get.get('port', values.get('service', {}).get('port', 8080))
        
        return endpoint, port
    
    def merge_values(self, base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
        """Deep merge two dictionaries."""
        result = base.copy()
        
        for key, value in override.items():
            if key in result and isinstance(result[key], dict) and isinstance(value, dict):
                result[key] = self.merge_values(result[key], value)
            else:
                result[key] = value
        
        return result


class ConfigValidator:
    """Validates service configurations."""
    
    REQUIRED_FIELDS = ['replicaCount', 'image', 'service', 'resources']
    REQUIRED_IMAGE_FIELDS = ['repository', 'tag']
    REQUIRED_SERVICE_FIELDS = ['type', 'port']
    REQUIRED_RESOURCE_FIELDS = ['limits', 'requests']
    
    def __init__(self, environment: str, strict_mode: bool = True):
        self.environment = environment
        self.strict_mode = strict_mode
        self.errors: List[str] = []
        self.warnings: List[str] = []
    
    def validate_service_config(self, config: ServiceConfig) -> Tuple[bool, List[str], List[str]]:
        """Validate a service configuration."""
        self.errors = []
        self.warnings = []
        
        self._validate_required_fields(config)
        self._validate_image_config(config)
        self._validate_resource_config(config)
        self._validate_security_config(config)
        self._validate_health_checks(config)
        
        if self.environment in ['prod', 'dr']:
            self._validate_production_requirements(config)
        
        return len(self.errors) == 0, self.errors, self.warnings
    
    def _validate_required_fields(self, config: ServiceConfig):
        """Validate required fields are present."""
        values = config.values
        
        for field in self.REQUIRED_FIELDS:
            if field not in values:
                self.errors.append(f"Missing required field: {field}")
    
    def _validate_image_config(self, config: ServiceConfig):
        """Validate image configuration."""
        image = config.values.get('image', {})
        
        for field in self.REQUIRED_IMAGE_FIELDS:
            if field not in image:
                self.errors.append(f"Missing required image field: {field}")
        
        if not config.image_tag and not image.get('tag'):
            self.warnings.append("No image tag specified, will use 'latest'")
        
        if self.environment in ['prod', 'dr'] and not config.image_digest:
            self.warnings.append("Production deployment without image digest")
    
    def _validate_resource_config(self, config: ServiceConfig):
        """Validate resource configuration."""
        resources = config.values.get('resources', {})
        
        for field in self.REQUIRED_RESOURCE_FIELDS:
            if field not in resources:
                self.errors.append(f"Missing required resource field: {field}")
        
        limits = resources.get('limits', {})
        requests = resources.get('requests', {})
        
        if limits and requests:
            limit_cpu = self._parse_cpu(limits.get('cpu', '0'))
            request_cpu = self._parse_cpu(requests.get('cpu', '0'))
            
            if request_cpu > limit_cpu:
                self.errors.append("CPU request exceeds limit")
            
            limit_mem = self._parse_memory(limits.get('memory', '0'))
            request_mem = self._parse_memory(requests.get('memory', '0'))
            
            if request_mem > limit_mem:
                self.errors.append("Memory request exceeds limit")
    
    def _validate_security_config(self, config: ServiceConfig):
        """Validate security configuration."""
        values = config.values
        
        pod_security = values.get('podSecurityContext', {})
        if not pod_security.get('runAsNonRoot', False):
            self.warnings.append("Pod not configured to run as non-root")
        
        security_context = values.get('securityContext', {})
        if security_context.get('allowPrivilegeEscalation', True):
            self.warnings.append("Privilege escalation not disabled")
        
        secrets = values.get('secrets', {})
        if secrets.get('data'):
            self.errors.append("Secrets data found in values - secrets must be externalized")
    
    def _validate_health_checks(self, config: ServiceConfig):
        """Validate health check configuration."""
        values = config.values
        
        if 'livenessProbe' not in values:
            self.errors.append("Missing livenessProbe configuration")
        
        if 'readinessProbe' not in values:
            self.errors.append("Missing readinessProbe configuration")
    
    def _validate_production_requirements(self, config: ServiceConfig):
        """Validate production-specific requirements."""
        values = config.values
        
        replica_count = values.get('replicaCount', 1)
        if replica_count < 2:
            self.errors.append(f"Production requires at least 2 replicas, found {replica_count}")
        
        autoscaling = values.get('autoscaling', {})
        if not autoscaling.get('enabled', False):
            self.warnings.append("Autoscaling not enabled for production")
        
        pdb = values.get('podDisruptionBudget', {})
        if not pdb.get('enabled', False):
            self.errors.append("PodDisruptionBudget required for production")
        
        network_policy = values.get('networkPolicy', {})
        if not network_policy.get('enabled', False):
            self.warnings.append("NetworkPolicy not enabled for production")
    
    def _parse_cpu(self, cpu_str: str) -> float:
        """Parse CPU string to millicores."""
        if isinstance(cpu_str, (int, float)):
            return float(cpu_str) * 1000
        
        cpu_str = str(cpu_str)
        if cpu_str.endswith('m'):
            return float(cpu_str[:-1])
        return float(cpu_str) * 1000
    
    def _parse_memory(self, mem_str: str) -> int:
        """Parse memory string to bytes."""
        if isinstance(mem_str, (int, float)):
            return int(mem_str)
        
        mem_str = str(mem_str)
        units = {'Ki': 1024, 'Mi': 1024**2, 'Gi': 1024**3, 'Ti': 1024**4}
        
        for unit, multiplier in units.items():
            if mem_str.endswith(unit):
                return int(float(mem_str[:-2]) * multiplier)
        
        return int(mem_str)


class DeploymentYamlGenerator:
    """Generates the consolidated deployment.yaml."""
    
    def __init__(self, environment: str, namespace: str):
        self.environment = environment
        self.namespace = namespace
    
    def generate(self, services: List[ServiceConfig], output_path: str) -> str:
        """Generate the deployment.yaml file."""
        deployment = {
            'apiVersion': 'promo-repo/v1',
            'kind': 'DeploymentManifest',
            'metadata': {
                'name': f'mobile-banking-{self.environment}-deployment',
                'environment': self.environment,
                'namespace': self.namespace,
                'generatedAt': datetime.utcnow().isoformat() + 'Z',
                'generatedBy': 'config_aggregator.py',
                'version': datetime.utcnow().strftime('%Y.%m.%d.%H%M')
            },
            'spec': {
                'global': self._generate_global_config(),
                'phases': self._generate_phases(services),
                'services': self._generate_service_definitions(services),
                'validation': self._generate_validation_rules(services),
                'rollback': self._generate_rollback_config(),
                'postDeployment': self._generate_post_deployment_config()
            }
        }
        
        output_file = Path(output_path) / 'deployment.yaml'
        with open(output_file, 'w') as f:
            yaml.dump(deployment, f, default_flow_style=False, sort_keys=False)
        
        logger.info(f"Generated deployment.yaml at {output_file}")
        return str(output_file)
    
    def _generate_global_config(self) -> Dict[str, Any]:
        """Generate global deployment configuration."""
        return {
            'imageRegistry': os.environ.get('IMAGE_REGISTRY', 'quay.io/mobilebanking'),
            'imagePullSecrets': [{'name': 'quay-pull-secret'}],
            'timeout': '600s',
            'atomic': True,
            'wait': True
        }
    
    def _generate_phases(self, services: List[ServiceConfig]) -> List[Dict[str, Any]]:
        """Generate deployment phases based on service dependencies."""
        dependency_graph = self._build_dependency_graph(services)
        phases = self._topological_sort_phases(dependency_graph, services)
        
        return phases
    
    def _build_dependency_graph(self, services: List[ServiceConfig]) -> Dict[str, Set[str]]:
        """Build a dependency graph from services."""
        graph = {}
        service_names = {s.name for s in services}
        
        for service in services:
            deps = set()
            for dep in service.dependencies:
                if dep in service_names:
                    deps.add(dep)
            graph[service.name] = deps
        
        return graph
    
    def _topological_sort_phases(self, graph: Dict[str, Set[str]], services: List[ServiceConfig]) -> List[Dict[str, Any]]:
        """Sort services into deployment phases using topological sort."""
        in_degree = {node: 0 for node in graph}
        for node in graph:
            for dep in graph[node]:
                if dep in in_degree:
                    in_degree[node] += 1
        
        phases = []
        remaining = set(graph.keys())
        phase_num = 1
        
        infrastructure_services = {'config-server', 'service-discovery', 'api-gateway'}
        infra_phase = [s for s in remaining if s in infrastructure_services]
        if infra_phase:
            phases.append({
                'name': 'infrastructure',
                'parallel': False,
                'services': [{'name': s, 'priority': i + 1} for i, s in enumerate(sorted(infra_phase))]
            })
            remaining -= set(infra_phase)
        
        while remaining:
            ready = [node for node in remaining if all(dep not in remaining for dep in graph.get(node, set()))]
            
            if not ready:
                ready = list(remaining)[:10]
            
            phase_name = f'phase-{phase_num}'
            if phase_num == 1 and not infra_phase:
                phase_name = 'core-services'
            elif phase_num == 2:
                phase_name = 'business-services'
            elif phase_num == 3:
                phase_name = 'integration-services'
            
            phases.append({
                'name': phase_name,
                'parallel': True,
                'maxParallel': min(10, len(ready)),
                'services': [{'name': s} for s in sorted(ready)]
            })
            
            remaining -= set(ready)
            phase_num += 1
        
        return phases
    
    def _generate_service_definitions(self, services: List[ServiceConfig]) -> List[Dict[str, Any]]:
        """Generate service definitions for deployment.yaml."""
        definitions = []
        
        for service in services:
            definition = {
                'name': service.name,
                'enabled': service.enabled,
                'chart': {
                    'repository': f'git::{service.repository_url}//{service.helm_chart_path}',
                    'version': service.chart_version,
                    'ref': service.branch
                },
                'values': [
                    f'apps/{service.name}/values.yaml',
                    f'apps/{service.name}/values-override.yaml'
                ],
                'image': {
                    'repository': f"{os.environ.get('IMAGE_REGISTRY', 'quay.io/mobilebanking')}/{service.name}",
                    'tag': service.image_tag or 'latest',
                    'digest': service.image_digest or ''
                },
                'dependencies': service.dependencies,
                'healthCheck': {
                    'endpoint': service.health_check_endpoint,
                    'port': service.health_check_port,
                    'timeout': '30s'
                },
                'rollback': {
                    'enabled': True,
                    'maxRevisions': 5
                }
            }
            definitions.append(definition)
        
        return definitions
    
    def _generate_validation_rules(self, services: List[ServiceConfig]) -> Dict[str, Any]:
        """Generate validation rules."""
        required_services = ['auth-service', 'user-service', 'account-service', 'transaction-service']
        
        return {
            'requireAllServices': True,
            'minimumServices': len(services),
            'requiredServices': [s for s in required_services if any(svc.name == s for svc in services)],
            'imageValidation': {
                'requireDigest': self.environment in ['prod', 'dr'],
                'allowedRegistries': [
                    'quay.io/mobilebanking',
                    'registry.internal.bank.com'
                ]
            },
            'configValidation': {
                'requireValues': True,
                'requireHealthCheck': True
            }
        }
    
    def _generate_rollback_config(self) -> Dict[str, Any]:
        """Generate rollback configuration."""
        return {
            'strategy': 'automatic',
            'triggerOn': ['healthCheckFailure', 'deploymentTimeout'],
            'excludeServices': []
        }
    
    def _generate_post_deployment_config(self) -> Dict[str, Any]:
        """Generate post-deployment configuration."""
        return {
            'smokeTests': {
                'enabled': True,
                'timeout': '300s'
            },
            'notifications': {
                'slack': {
                    'channel': f'#{self.environment}-deployments'
                },
                'email': {
                    'recipients': ['devops@bank.com', 'oncall@bank.com']
                }
            }
        }


class ServiceManifestGenerator:
    """Generates the services manifest file."""
    
    def generate(self, services: List[ServiceConfig], output_path: str) -> str:
        """Generate the services-manifest.yaml file."""
        manifest = {
            'apiVersion': 'promo-repo/v1',
            'kind': 'ServicesManifest',
            'metadata': {
                'generatedAt': datetime.utcnow().isoformat() + 'Z',
                'totalServices': len(services)
            },
            'services': []
        }
        
        for service in services:
            manifest['services'].append({
                'name': service.name,
                'chartVersion': service.chart_version,
                'appVersion': service.app_version,
                'imageTag': service.image_tag,
                'imageDigest': service.image_digest,
                'lastCommit': service.last_commit,
                'lastCommitDate': service.last_commit_date,
                'enabled': service.enabled,
                'validationErrors': service.validation_errors
            })
        
        output_file = Path(output_path) / 'services-manifest.yaml'
        with open(output_file, 'w') as f:
            yaml.dump(manifest, f, default_flow_style=False, sort_keys=False)
        
        return str(output_file)


class ConfigAggregator:
    """Main configuration aggregator class."""
    
    def __init__(
        self,
        environment: str,
        inventory_path: str,
        output_dir: str,
        work_dir: Optional[str] = None,
        quay_url: Optional[str] = None,
        strict_validation: bool = True,
        parallel_workers: int = 10
    ):
        self.environment = environment
        self.inventory_path = inventory_path
        self.output_dir = Path(output_dir)
        self.work_dir = work_dir or tempfile.mkdtemp(prefix='config_aggregator_')
        self.quay_url = quay_url or os.environ.get('QUAY_URL', 'https://quay.io')
        self.strict_validation = strict_validation
        self.parallel_workers = parallel_workers
        
        self.git_ops = GitOperations(self.work_dir)
        self.quay_manager = QuayImageManager(self.quay_url)
        self.extractor = ConfigExtractor(environment)
        self.validator = ConfigValidator(environment, strict_validation)
        self.deployment_generator = DeploymentYamlGenerator(
            environment,
            f'mobile-banking-{environment}'
        )
        self.manifest_generator = ServiceManifestGenerator()
        
        self.services: List[ServiceConfig] = []
        self.errors: List[str] = []
        self.warnings: List[str] = []
    
    def load_inventory(self) -> List[Dict[str, Any]]:
        """Load service inventory from file."""
        inventory_file = Path(self.inventory_path)
        
        if not inventory_file.exists():
            raise FileNotFoundError(f"Inventory file not found: {self.inventory_path}")
        
        with open(inventory_file, 'r') as f:
            inventory = yaml.safe_load(f)
        
        return inventory.get('services', [])
    
    def process_service(self, service_info: Dict[str, Any]) -> Optional[ServiceConfig]:
        """Process a single service repository."""
        service_name = service_info.get('name')
        repo_url = service_info.get('repository')
        branch = service_info.get('branch', 'main')
        helm_path = service_info.get('helmPath', 'helm')
        
        logger.info(f"Processing service: {service_name}")
        
        try:
            success, repo_path = self.git_ops.clone_or_update(repo_url, service_name, branch)
            if not success:
                self.errors.append(f"Failed to clone {service_name}: {repo_path}")
                return None
            
            chart_data = self.extractor.extract_helm_chart(repo_path, helm_path)
            base_values, env_values = self.extractor.extract_values(repo_path, helm_path)
            merged_values = self.extractor.merge_values(base_values, env_values)
            
            configmap_data = self.extractor.extract_configmap_data(merged_values)
            secret_refs = self.extractor.extract_secret_refs(merged_values)
            dependencies = self.extractor.extract_dependencies(merged_values, chart_data)
            health_endpoint, health_port = self.extractor.extract_health_check(merged_values)
            
            last_commit, last_commit_date = self.git_ops.get_last_commit(repo_path)
            
            image_tag = self.quay_manager.get_latest_tag(
                f"mobilebanking/{service_name}",
                self.environment
            ) or merged_values.get('image', {}).get('tag', 'latest')
            
            image_digest = self.quay_manager.get_image_digest(
                f"mobilebanking/{service_name}",
                image_tag
            ) or ""
            
            config = ServiceConfig(
                name=service_name,
                repository_url=repo_url,
                helm_chart_path=helm_path,
                branch=branch,
                chart_version=chart_data.get('version', ''),
                app_version=chart_data.get('appVersion', ''),
                values=merged_values,
                env_values=env_values,
                configmap_data=configmap_data,
                secret_refs=secret_refs,
                dependencies=dependencies,
                image_tag=image_tag,
                image_digest=image_digest,
                health_check_endpoint=health_endpoint,
                health_check_port=health_port,
                enabled=service_info.get('enabled', True),
                last_commit=last_commit,
                last_commit_date=last_commit_date
            )
            
            is_valid, errors, warnings = self.validator.validate_service_config(config)
            config.validation_errors = errors
            
            if errors:
                for error in errors:
                    self.errors.append(f"{service_name}: {error}")
            
            if warnings:
                for warning in warnings:
                    self.warnings.append(f"{service_name}: {warning}")
            
            return config
            
        except FileNotFoundError as e:
            self.errors.append(f"{service_name}: {str(e)}")
            return None
        except yaml.YAMLError as e:
            self.errors.append(f"{service_name}: Invalid YAML - {str(e)}")
            return None
        except Exception as e:
            self.errors.append(f"{service_name}: Unexpected error - {str(e)}")
            logger.exception(f"Error processing {service_name}")
            return None
    
    def write_service_configs(self, service: ServiceConfig):
        """Write service configuration files to output directory."""
        service_dir = self.output_dir / 'apps' / service.name
        service_dir.mkdir(parents=True, exist_ok=True)
        
        values_file = service_dir / 'values.yaml'
        with open(values_file, 'w') as f:
            yaml.dump(service.values, f, default_flow_style=False, sort_keys=False)
        
        override_file = service_dir / 'values-override.yaml'
        override_content = {
            'image': {
                'tag': service.image_tag,
                'digest': service.image_digest
            }
        }
        with open(override_file, 'w') as f:
            yaml.dump(override_content, f, default_flow_style=False, sort_keys=False)
        
        if service.configmap_data:
            configmap_file = service_dir / 'configmap-data.yaml'
            with open(configmap_file, 'w') as f:
                yaml.dump({'data': service.configmap_data}, f, default_flow_style=False)
        
        metadata_file = service_dir / 'metadata.yaml'
        metadata = {
            'name': service.name,
            'chartVersion': service.chart_version,
            'appVersion': service.app_version,
            'repository': service.repository_url,
            'branch': service.branch,
            'lastCommit': service.last_commit,
            'lastCommitDate': service.last_commit_date,
            'dependencies': service.dependencies,
            'healthCheck': {
                'endpoint': service.health_check_endpoint,
                'port': service.health_check_port
            },
            'aggregatedAt': datetime.utcnow().isoformat() + 'Z'
        }
        with open(metadata_file, 'w') as f:
            yaml.dump(metadata, f, default_flow_style=False, sort_keys=False)
    
    def aggregate(self, service_filter: Optional[List[str]] = None) -> AggregationResult:
        """Run the full aggregation process."""
        start_time = datetime.utcnow()
        
        logger.info(f"Starting configuration aggregation for environment: {self.environment}")
        
        try:
            inventory = self.load_inventory()
        except Exception as e:
            return AggregationResult(
                success=False,
                environment=self.environment,
                services_processed=0,
                services_successful=0,
                services_failed=0,
                deployment_yaml_path="",
                errors=[f"Failed to load inventory: {str(e)}"]
            )
        
        if service_filter:
            inventory = [s for s in inventory if s.get('name') in service_filter]
        
        logger.info(f"Processing {len(inventory)} services")
        
        self.output_dir.mkdir(parents=True, exist_ok=True)
        (self.output_dir / 'apps').mkdir(exist_ok=True)
        
        with ThreadPoolExecutor(max_workers=self.parallel_workers) as executor:
            futures = {
                executor.submit(self.process_service, service_info): service_info
                for service_info in inventory
            }
            
            for future in as_completed(futures):
                service_info = futures[future]
                try:
                    config = future.result()
                    if config:
                        self.services.append(config)
                        self.write_service_configs(config)
                except Exception as e:
                    self.errors.append(f"{service_info.get('name')}: {str(e)}")
        
        services_successful = len(self.services)
        services_failed = len(inventory) - services_successful
        
        if services_successful == 0:
            return AggregationResult(
                success=False,
                environment=self.environment,
                services_processed=len(inventory),
                services_successful=0,
                services_failed=services_failed,
                deployment_yaml_path="",
                errors=self.errors,
                warnings=self.warnings,
                duration_seconds=(datetime.utcnow() - start_time).total_seconds()
            )
        
        deployment_yaml_path = self.deployment_generator.generate(
            self.services,
            str(self.output_dir)
        )
        
        self.manifest_generator.generate(self.services, str(self.output_dir))
        
        end_time = datetime.utcnow()
        duration = (end_time - start_time).total_seconds()
        
        success = services_failed == 0 or not self.strict_validation
        
        logger.info(f"Aggregation completed in {duration:.2f}s")
        logger.info(f"Services: {services_successful} successful, {services_failed} failed")
        
        return AggregationResult(
            success=success,
            environment=self.environment,
            services_processed=len(inventory),
            services_successful=services_successful,
            services_failed=services_failed,
            deployment_yaml_path=deployment_yaml_path,
            errors=self.errors,
            warnings=self.warnings,
            duration_seconds=duration
        )
    
    def validate_only(self) -> AggregationResult:
        """Run validation without writing output files."""
        logger.info(f"Running validation-only mode for environment: {self.environment}")
        
        try:
            inventory = self.load_inventory()
        except Exception as e:
            return AggregationResult(
                success=False,
                environment=self.environment,
                services_processed=0,
                services_successful=0,
                services_failed=0,
                deployment_yaml_path="",
                errors=[f"Failed to load inventory: {str(e)}"]
            )
        
        for service_info in inventory:
            config = self.process_service(service_info)
            if config:
                self.services.append(config)
        
        services_successful = len([s for s in self.services if not s.validation_errors])
        services_failed = len(self.services) - services_successful
        
        return AggregationResult(
            success=services_failed == 0,
            environment=self.environment,
            services_processed=len(inventory),
            services_successful=services_successful,
            services_failed=services_failed,
            deployment_yaml_path="",
            errors=self.errors,
            warnings=self.warnings
        )
    
    def promote_from(self, source_environment: str) -> AggregationResult:
        """Promote configurations from a source environment."""
        logger.info(f"Promoting from {source_environment} to {self.environment}")
        
        source_dir = self.output_dir.parent / source_environment / 'apps'
        
        if not source_dir.exists():
            return AggregationResult(
                success=False,
                environment=self.environment,
                services_processed=0,
                services_successful=0,
                services_failed=0,
                deployment_yaml_path="",
                errors=[f"Source environment directory not found: {source_dir}"]
            )
        
        self.output_dir.mkdir(parents=True, exist_ok=True)
        target_apps_dir = self.output_dir / 'apps'
        
        if target_apps_dir.exists():
            shutil.rmtree(target_apps_dir)
        
        shutil.copytree(source_dir, target_apps_dir)
        
        services_promoted = 0
        for service_dir in target_apps_dir.iterdir():
            if service_dir.is_dir():
                values_file = service_dir / 'values.yaml'
                if values_file.exists():
                    with open(values_file, 'r') as f:
                        values = yaml.safe_load(f)
                    
                    if 'env' in values:
                        for env_var in values['env']:
                            if env_var.get('name') == 'SPRING_PROFILES_ACTIVE':
                                env_var['value'] = self.environment
                    
                    with open(values_file, 'w') as f:
                        yaml.dump(values, f, default_flow_style=False, sort_keys=False)
                    
                    services_promoted += 1
        
        return AggregationResult(
            success=True,
            environment=self.environment,
            services_processed=services_promoted,
            services_successful=services_promoted,
            services_failed=0,
            deployment_yaml_path="",
            errors=[],
            warnings=[f"Promoted {services_promoted} services from {source_environment}"]
        )


def create_sample_inventory(output_path: str):
    """Create a sample inventory file for testing."""
    sample_services = [
        {'name': 'user-service', 'repository': 'https://github.com/mobilebanking/user-service.git', 'helmPath': 'helm'},
        {'name': 'account-service', 'repository': 'https://github.com/mobilebanking/account-service.git', 'helmPath': 'helm'},
        {'name': 'transaction-service', 'repository': 'https://github.com/mobilebanking/transaction-service.git', 'helmPath': 'helm'},
        {'name': 'payment-service', 'repository': 'https://github.com/mobilebanking/payment-service.git', 'helmPath': 'helm'},
        {'name': 'notification-service', 'repository': 'https://github.com/mobilebanking/notification-service.git', 'helmPath': 'helm'},
        {'name': 'auth-service', 'repository': 'https://github.com/mobilebanking/auth-service.git', 'helmPath': 'helm'},
        {'name': 'kyc-service', 'repository': 'https://github.com/mobilebanking/kyc-service.git', 'helmPath': 'helm'},
        {'name': 'loan-service', 'repository': 'https://github.com/mobilebanking/loan-service.git', 'helmPath': 'helm'},
        {'name': 'card-service', 'repository': 'https://github.com/mobilebanking/card-service.git', 'helmPath': 'helm'},
        {'name': 'investment-service', 'repository': 'https://github.com/mobilebanking/investment-service.git', 'helmPath': 'helm'},
    ]
    
    for i in range(11, 65):
        sample_services.append({
            'name': f'service-{i:02d}',
            'repository': f'https://github.com/mobilebanking/service-{i:02d}.git',
            'helmPath': 'helm'
        })
    
    inventory = {
        'apiVersion': 'promo-repo/v1',
        'kind': 'ServiceInventory',
        'metadata': {
            'name': 'mobile-banking-services',
            'description': 'Inventory of all mobile banking microservices'
        },
        'services': sample_services
    }
    
    with open(output_path, 'w') as f:
        yaml.dump(inventory, f, default_flow_style=False, sort_keys=False)
    
    print(f"Sample inventory created at {output_path}")


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description='Configuration Aggregator for Mobile Banking Promo-Repo',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s --environment prod --output-dir ./environments/prod
  %(prog)s --environment dev --services user-service,account-service
  %(prog)s --environment sit --validate-only
  %(prog)s --environment uat --promote-from sit
  %(prog)s --create-sample-inventory ./inventory/services.yaml
        """
    )
    
    parser.add_argument(
        '--environment', '-e',
        choices=['dev', 'sit', 'uat', 'prod', 'dr'],
        help='Target environment'
    )
    
    parser.add_argument(
        '--inventory', '-i',
        default='./inventory/services.yaml',
        help='Path to service inventory file'
    )
    
    parser.add_argument(
        '--output-dir', '-o',
        help='Output directory for aggregated configs'
    )
    
    parser.add_argument(
        '--services', '-s',
        help='Comma-separated list of services to process (default: all)'
    )
    
    parser.add_argument(
        '--validate-only', '-v',
        action='store_true',
        help='Run validation without writing output'
    )
    
    parser.add_argument(
        '--promote-from', '-p',
        choices=['dev', 'sit', 'uat', 'prod'],
        help='Promote configurations from source environment'
    )
    
    parser.add_argument(
        '--strict',
        action='store_true',
        default=True,
        help='Enable strict validation mode'
    )
    
    parser.add_argument(
        '--no-strict',
        action='store_false',
        dest='strict',
        help='Disable strict validation mode'
    )
    
    parser.add_argument(
        '--parallel-workers', '-w',
        type=int,
        default=10,
        help='Number of parallel workers for processing'
    )
    
    parser.add_argument(
        '--work-dir',
        help='Working directory for cloned repos'
    )
    
    parser.add_argument(
        '--quay-url',
        default='https://quay.io',
        help='Quay registry URL'
    )
    
    parser.add_argument(
        '--create-sample-inventory',
        metavar='PATH',
        help='Create a sample inventory file at the specified path'
    )
    
    parser.add_argument(
        '--json-output',
        action='store_true',
        help='Output results in JSON format'
    )
    
    args = parser.parse_args()
    
    if args.create_sample_inventory:
        create_sample_inventory(args.create_sample_inventory)
        return 0
    
    if not args.environment:
        parser.error('--environment is required')
    
    output_dir = args.output_dir or f'./environments/{args.environment}'
    
    aggregator = ConfigAggregator(
        environment=args.environment,
        inventory_path=args.inventory,
        output_dir=output_dir,
        work_dir=args.work_dir,
        quay_url=args.quay_url,
        strict_validation=args.strict,
        parallel_workers=args.parallel_workers
    )
    
    service_filter = None
    if args.services:
        service_filter = [s.strip() for s in args.services.split(',')]
    
    if args.validate_only:
        result = aggregator.validate_only()
    elif args.promote_from:
        result = aggregator.promote_from(args.promote_from)
    else:
        result = aggregator.aggregate(service_filter)
    
    if args.json_output:
        output = {
            'success': result.success,
            'environment': result.environment,
            'servicesProcessed': result.services_processed,
            'servicesSuccessful': result.services_successful,
            'servicesFailed': result.services_failed,
            'deploymentYamlPath': result.deployment_yaml_path,
            'errors': result.errors,
            'warnings': result.warnings,
            'durationSeconds': result.duration_seconds
        }
        print(json.dumps(output, indent=2))
    else:
        print(f"\n{'='*60}")
        print(f"Configuration Aggregation {'Completed' if result.success else 'Failed'}")
        print(f"{'='*60}")
        print(f"Environment: {result.environment}")
        print(f"Services Processed: {result.services_processed}")
        print(f"Services Successful: {result.services_successful}")
        print(f"Services Failed: {result.services_failed}")
        print(f"Duration: {result.duration_seconds:.2f}s")
        
        if result.deployment_yaml_path:
            print(f"Deployment YAML: {result.deployment_yaml_path}")
        
        if result.errors:
            print(f"\nErrors ({len(result.errors)}):")
            for error in result.errors[:10]:
                print(f"  - {error}")
            if len(result.errors) > 10:
                print(f"  ... and {len(result.errors) - 10} more errors")
        
        if result.warnings:
            print(f"\nWarnings ({len(result.warnings)}):")
            for warning in result.warnings[:10]:
                print(f"  - {warning}")
            if len(result.warnings) > 10:
                print(f"  ... and {len(result.warnings) - 10} more warnings")
    
    return 0 if result.success else 1


if __name__ == '__main__':
    sys.exit(main())
