# Mobile Banking Platform

A production-grade microservice-based mobile banking platform MVP with Auth Service, User Service, API Gateway, and React Native frontend. The system is deployable on both GKE and AWS EKS using identical Helm charts and Jenkins CI/CD pipelines.

## Architecture Overview

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                              Mobile Banking Platform                         │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                              │
│  ┌──────────────┐                                                           │
│  │ React Native │                                                           │
│  │  Mobile App  │                                                           │
│  └──────┬───────┘                                                           │
│         │                                                                    │
│         ▼                                                                    │
│  ┌──────────────────────────────────────────────────────────────────────┐   │
│  │                         API Gateway (8080)                            │   │
│  │  - Request Routing                                                    │   │
│  │  - JWT Authentication                                                 │   │
│  │  - Rate Limiting (100 req/min)                                       │   │
│  │  - Circuit Breaker                                                    │   │
│  └──────────────────────────────────────────────────────────────────────┘   │
│         │                                    │                               │
│         ▼                                    ▼                               │
│  ┌──────────────────┐              ┌──────────────────┐                     │
│  │  Auth Service    │              │  User Service    │                     │
│  │     (8081)       │              │     (8082)       │                     │
│  │                  │              │                  │                     │
│  │ - JWT + OAuth2   │              │ - Registration   │                     │
│  │ - Token Refresh  │              │ - Profile Mgmt   │                     │
│  │ - Password Hash  │              │ - KYC Status     │                     │
│  └────────┬─────────┘              └────────┬─────────┘                     │
│           │                                  │                               │
│           ▼                                  ▼                               │
│  ┌──────────────────┐              ┌──────────────────┐                     │
│  │   PostgreSQL     │              │   PostgreSQL     │                     │
│  │   (auth_db)      │              │   (user_db)      │                     │
│  └──────────────────┘              └──────────────────┘                     │
│                                                                              │
│  ┌──────────────────────────────────────────────────────────────────────┐   │
│  │                      Observability Stack                              │   │
│  │  Prometheus (9090) │ Grafana (3000) │ Jaeger (16686)                 │   │
│  └──────────────────────────────────────────────────────────────────────┘   │
│                                                                              │
└─────────────────────────────────────────────────────────────────────────────┘
```

## Technology Stack

| Component | Technology |
|-----------|------------|
| Backend Framework | Spring Boot 3.2.0 (Java 17) |
| Frontend | React Native 0.73.0 |
| Database | PostgreSQL 15 |
| Authentication | JWT + OAuth2 (JJWT 0.12.3) |
| API Gateway | Spring Cloud Gateway |
| Containerization | Docker (multi-stage builds) |
| Orchestration | Kubernetes (GKE / EKS) |
| Infrastructure | Terraform |
| CI/CD | Jenkins |
| Observability | Prometheus, Grafana, Jaeger |

## Project Structure

```
mobile-banking-app/
├── services/
│   ├── auth-service/          # Authentication microservice
│   ├── user-service/          # User management microservice
│   └── api-gateway/           # API Gateway
├── mobile-app/                # React Native mobile application
├── helm/
│   └── charts/
│       ├── auth-service/      # Helm chart for Auth Service
│       ├── user-service/      # Helm chart for User Service
│       └── api-gateway/       # Helm chart for API Gateway
├── terraform/
│   ├── modules/
│   │   ├── vpc-gcp/          # GCP VPC module
│   │   ├── gke/              # GKE cluster module
│   │   ├── vpc-aws/          # AWS VPC module
│   │   └── eks/              # EKS cluster module
│   └── environments/
│       ├── dev/              # Development environment
│       └── prod/             # Production environment
├── jenkins/
│   ├── pipelines/            # Jenkinsfile for each service
│   └── shared-libraries/     # Shared Jenkins library functions
├── observability/
│   ├── prometheus/           # Prometheus configuration
│   └── grafana/              # Grafana dashboards and datasources
├── docs/                     # Architecture and API documentation
└── docker-compose.yml        # Local development setup
```

## Quick Start

### Prerequisites

- Docker and Docker Compose
- Java 17 (for local development)
- Node.js 18+ (for React Native)
- kubectl (for Kubernetes deployment)
- Helm 3.x (for Kubernetes deployment)
- Terraform 1.5+ (for infrastructure provisioning)

### Local Development

1. Clone the repository:
```bash
git clone https://github.com/kranthimj23/mobile-banking-app.git
cd mobile-banking-app
```

2. Start all services with Docker Compose:
```bash
docker-compose up -d
```

3. Access the services:
   - API Gateway: http://localhost:8080
   - Auth Service: http://localhost:8081
   - User Service: http://localhost:8082
   - Prometheus: http://localhost:9090
   - Grafana: http://localhost:3000 (admin/admin)
   - Jaeger: http://localhost:16686

4. Test the API:
```bash
# Register a new user
curl -X POST http://localhost:8080/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{
    "email": "user@example.com",
    "username": "testuser",
    "password": "Password123!",
    "firstName": "John",
    "lastName": "Doe"
  }'

# Login
curl -X POST http://localhost:8080/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{
    "email": "user@example.com",
    "password": "Password123!"
  }'
```

### React Native Mobile App

1. Navigate to the mobile app directory:
```bash
cd mobile-app
```

2. Install dependencies:
```bash
npm install
```

3. Start the Metro bundler:
```bash
npm start
```

4. Run on iOS or Android:
```bash
npm run ios
# or
npm run android
```

## Deployment

### GKE Deployment

1. Provision GKE cluster:
```bash
cd terraform/environments/dev
terraform init
terraform plan -var="gcp_project_id=your-project-id"
terraform apply -var="gcp_project_id=your-project-id"
```

2. Configure kubectl:
```bash
gcloud container clusters get-credentials mobile-banking-dev --region us-central1
```

3. Create namespace:
```bash
kubectl create namespace mobile-banking-dev
```

4. Deploy services with Helm:
```bash
# Deploy Auth Service
helm upgrade --install auth-service helm/charts/auth-service \
  --namespace mobile-banking-dev \
  -f helm/charts/auth-service/values-dev.yaml

# Deploy User Service
helm upgrade --install user-service helm/charts/user-service \
  --namespace mobile-banking-dev \
  -f helm/charts/user-service/values-dev.yaml

# Deploy API Gateway
helm upgrade --install api-gateway helm/charts/api-gateway \
  --namespace mobile-banking-dev \
  -f helm/charts/api-gateway/values-dev.yaml
```

### EKS Deployment

1. Provision EKS cluster:
```bash
cd terraform/environments/dev
# Modify main.tf to use EKS module instead of GKE
terraform init
terraform plan
terraform apply
```

2. Configure kubectl:
```bash
aws eks update-kubeconfig --name mobile-banking-dev --region us-east-1
```

3. Deploy services (same Helm commands as GKE):
```bash
kubectl create namespace mobile-banking-dev

helm upgrade --install auth-service helm/charts/auth-service \
  --namespace mobile-banking-dev \
  -f helm/charts/auth-service/values-dev.yaml

helm upgrade --install user-service helm/charts/user-service \
  --namespace mobile-banking-dev \
  -f helm/charts/user-service/values-dev.yaml

helm upgrade --install api-gateway helm/charts/api-gateway \
  --namespace mobile-banking-dev \
  -f helm/charts/api-gateway/values-dev.yaml
```

## Environment Configuration

### Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `DB_HOST` | Database host | localhost |
| `DB_PORT` | Database port | 5432 |
| `DB_NAME` | Database name | auth_db / user_db |
| `DB_USERNAME` | Database username | postgres |
| `DB_PASSWORD` | Database password | postgres |
| `JWT_SECRET` | JWT signing secret | (required) |
| `JWT_EXPIRATION` | JWT token expiration (ms) | 3600000 |
| `REDIS_HOST` | Redis host (for rate limiting) | localhost |
| `REDIS_PORT` | Redis port | 6379 |

### Helm Values Files

Each service has environment-specific values files:
- `values.yaml` - Default values
- `values-dev.yaml` - Development environment
- `values-staging.yaml` - Staging environment
- `values-prod.yaml` - Production environment

## API Documentation

### Auth Service Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/v1/auth/register` | Register new user |
| POST | `/api/v1/auth/login` | User login |
| POST | `/api/v1/auth/refresh` | Refresh access token |
| POST | `/api/v1/auth/logout` | User logout |
| GET | `/api/v1/auth/me` | Get current user |
| POST | `/api/v1/auth/change-password` | Change password |

### User Service Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/v1/users/{id}` | Get user by ID |
| GET | `/api/v1/users/auth/{authId}` | Get user by auth ID |
| PUT | `/api/v1/users/{id}` | Update user |
| GET | `/api/v1/users/{id}/profile` | Get user profile |
| PUT | `/api/v1/users/{id}/profile` | Update user profile |

Full OpenAPI specifications are available at:
- Auth Service: http://localhost:8081/swagger-ui.html
- User Service: http://localhost:8082/swagger-ui.html

## CI/CD Pipeline

The Jenkins pipeline includes the following stages:

1. **Build** - Compile code and dependencies
2. **Unit Tests** - Run unit tests
3. **Integration Tests** - Run integration tests
4. **Code Quality** - SonarQube analysis
5. **Docker Build** - Build Docker image
6. **Docker Push** - Push to container registry
7. **Helm Lint** - Validate Helm charts
8. **Helm Dry Run** - Test deployment
9. **Deploy** - Deploy to Kubernetes
10. **Smoke Tests** - Verify deployment

## Monitoring and Observability

### Prometheus Metrics

All services expose metrics at `/actuator/prometheus`:
- HTTP request rates and latencies
- JVM memory and GC metrics
- Database connection pool metrics
- Custom business metrics

### Grafana Dashboards

Pre-configured dashboards available:
- Mobile Banking Overview
- Service Health
- Request Rates and Latencies
- Error Rates

### Distributed Tracing

Jaeger integration for cross-service request tracing:
- Trace propagation via HTTP headers
- Service dependency visualization
- Latency analysis

## Security

### Authentication

- JWT tokens with RS256 signing
- Refresh token rotation
- Token blacklisting on logout
- Password hashing with bcrypt (strength 12)

### Rate Limiting

- 100 requests per minute per user
- Redis-backed rate limiter
- Configurable per endpoint

### Network Security

- TLS termination at ingress
- Network policies for pod-to-pod communication
- Kubernetes secrets for sensitive data

## Extending the Platform

### Adding Loan Service

1. Create service directory:
```bash
mkdir -p services/loan-service
```

2. Copy structure from auth-service or user-service

3. Create Helm chart:
```bash
cp -r helm/charts/auth-service helm/charts/loan-service
```

4. Update values and templates

5. Add Jenkins pipeline:
```bash
cp jenkins/pipelines/Jenkinsfile-auth-service jenkins/pipelines/Jenkinsfile-loan-service
```

6. Update API Gateway routes in `api-gateway/src/main/resources/application.yml`

### Adding Notification Service

Follow the same pattern as Loan Service. The architecture supports:
- Email notifications
- Push notifications
- SMS notifications
- In-app notifications

## Troubleshooting

### Common Issues

1. **Database connection failed**
   - Check if PostgreSQL is running
   - Verify connection credentials
   - Check network connectivity

2. **JWT token invalid**
   - Verify JWT_SECRET matches across services
   - Check token expiration
   - Ensure clock sync between services

3. **Rate limit exceeded**
   - Check Redis connectivity
   - Verify rate limit configuration
   - Review request patterns

### Health Checks

All services expose health endpoints:
- `/health` - Liveness probe
- `/ready` - Readiness probe
- `/actuator/health` - Detailed health info

## Contributing

1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Run tests
5. Submit a pull request

## License

This project is licensed under the MIT License.
