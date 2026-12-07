import dataclasses
import json
import re
from datetime import datetime
from pathlib import Path

import boto3
import yaml
from dotenv import dotenv_values


class OCSConfig:
    GITHUB_STACK = "github"
    EC2_TMP_STACK = "ec2tmp"
    DOMAINS_STACK = "domains"
    S3_STACK = "s3"
    VPC_STACK = "vpc"
    ECR_STACK = "ecr"
    RDS_STACK = "rds"
    REDIS_STACK = "redis"
    DJANGO_STACK = "django"
    SES_INBOUND_STACK = "ses-inbound"
    WAF_STACK = "waf"
    GUARD_DUTY_STACK = "guardduty"
    SECURITYHUB_STACK = "securityhub"
    DETECTIVE_STACK = "detective"
    MONITORING_STACK = "monitoring"

    ALL_STACKS = [
        GITHUB_STACK,
        EC2_TMP_STACK,
        DOMAINS_STACK,
        S3_STACK,
        VPC_STACK,
        ECR_STACK,
        RDS_STACK,
        REDIS_STACK,
        DJANGO_STACK,
        SES_INBOUND_STACK,
        WAF_STACK,
        GUARD_DUTY_STACK,
        SECURITYHUB_STACK,
        DETECTIVE_STACK,
        MONITORING_STACK,
    ]

    LOG_GROUP_DJANGO = "DjangoLogs"
    LOG_GROUP_DJANGO_MIGRATIONS = "DjangoMigrationLogs"
    LOG_GROUP_CELERY = "CeleryWorkerLogs"
    LOG_GROUP_CELERY_BACKGROUND = "CeleryBackgroundWorkerLogs"
    LOG_GROUP_CELERY_EVALUATIONS = "CeleryEvaluationsWorkerLogs"
    LOG_GROUP_BEAT = "CeleryBeatLogs"

    CONTAINER_PORT = 8000

    def __init__(self, env: str):
        if not env:
            raise Exception("No environment specified")

        env_path = Path(f".env.{env}")
        if not env_path.exists():
            raise Exception(f"Environment file not found: {env_path}")

        self._config = dotenv_values(env_path)
        self.environment = env
        self.account = self._config["CDK_ACCOUNT"]
        self.region = self._config["CDK_REGION"]

        self.email_domain = self._config["EMAIL_DOMAIN"]
        raw_inbound = self._config.get("EMAIL_INBOUND_DOMAINS", "") or ""
        self.email_inbound_domains = [
            d.strip() for d in raw_inbound.split(",") if d.strip()
        ]
        self.domain_name = self._config["DOMAIN_NAME"]
        # Extra hosts that point at the load balancer and are redirected to
        # `domain_name`, e.g. the apex domain when `domain_name` is `www.`.
        raw_redirect = self._config.get("REDIRECT_DOMAINS", "") or ""
        self.redirect_domains = [
            d.strip() for d in raw_redirect.split(",") if d.strip()
        ]
        # Where the Django app actually serves anymail's SES inbound webhook.
        # Decoupled from `domain_name` so the webhook URL doesn't have to move
        # in lockstep with the apex domain during a domain migration.
        self.anymail_webhook_domain = (
            self._config.get("ANYMAIL_WEBHOOK_DOMAIN") or self.domain_name
        )

        self.app_name = self._config.get("APP_NAME", "ocs")
        self.maintenance_window = self._config.get(
            "MAINTENANCE_WINDOW", "Mon:00:00-Mon:03:00"
        )

        # RDS storage autoscales between these two values. Keep
        # RDS_ALLOCATED_STORAGE in step with the volume's real size after an
        # autoscaling event, otherwise the free-storage alarm threshold (a
        # percentage of this value) drifts from the actual volume.
        self.rds_allocated_storage = int(
            self._config.get("RDS_ALLOCATED_STORAGE") or 20
        )
        self.rds_max_allocated_storage = int(
            self._config.get("RDS_MAX_ALLOCATED_STORAGE") or 100
        )

        self.github_repo = self._config.get("GITHUB_REPO", "dimagi/open-chat-studio")
        self.allowed_hosts = self._config["DJANGO_ALLOWED_HOSTS"]

        self._validate_json_field("TEAM_METADATA_FIELDS")

    def _validate_json_field(self, key):
        value = self._config.get(key)
        if value:
            try:
                json.loads(value)
            except json.JSONDecodeError as e:
                raise Exception(f"Invalid JSON in {key}: {e}") from e

    def stack_name(self, name: str):
        if name not in self.ALL_STACKS:
            raise Exception(f"Invalid stack name: {name}")
        return self.make_name(f"{name}-stack", include_region=True)

    def cdk_env(self):
        import aws_cdk as cdk

        return cdk.Environment(account=self.account, region=self.region)

    def make_name(self, name: str = "", include_region=False):
        name = f"-{name}" if name else ""
        if include_region:
            return f"{self.app_name}-{self.environment}-{self.region}{name}"
        return f"{self.app_name}-{self.environment}{name}"

    def make_secret_name(self, name: str):
        if re.match(r"-[a-zA-Z]{6}$", name):
            raise Exception(
                "Secret name should not end with a hyphen and 6 characters."
                "See https://docs.aws.amazon.com/secretsmanager/latest/userguide/troubleshoot.html#ARN_secretnamehyphen"
            )
        return f"{self.app_name}/{self.environment}/{name}"

    @property
    def rds_db_name(self):
        """Name of the RDS database.
        Must start with a letter and contain only alphanumeric characters."""

        name = re.sub(r"[^a-zA-Z0-9]", "", self.app_name).lower()
        if not name:
            raise Exception("Invalid RDS database name")
        return name

    @property
    def ecs_cluster_name(self):
        return self.make_name("Cluster")

    @property
    def ecs_django_service_name(self):
        return self.make_name("Django")

    @property
    def ecs_celery_service_name(self):
        return self.make_name("Celery")

    @property
    def ecs_celery_background_service_name(self):
        return self.make_name("CeleryBackground")

    @property
    def ecs_celery_evaluations_service_name(self):
        return self.make_name("CeleryEvaluations")

    @property
    def ecs_celery_beat_service_name(self):
        return self.make_name("CeleryBeat")

    @property
    def ecs_services(self):
        """Canonical CLI key -> (service name, container name) for every ECS service.

        Anything that enumerates services -- the deploy role's IAM policy, the
        `--services` CLI flag, the GitHub deploy workflow -- derives from this so
        adding a service can't leave one of them silently behind.
        """
        return {
            "django": (self.ecs_django_service_name, "web"),
            "celery": (self.ecs_celery_service_name, "celery-worker"),
            "celery-background": (
                self.ecs_celery_background_service_name,
                "celery-background-worker",
            ),
            "celery-evaluations": (
                self.ecs_celery_evaluations_service_name,
                "celery-evaluations-worker",
            ),
            "beat": (self.ecs_celery_beat_service_name, "celery-beat"),
        }

    @property
    def ecr_repo_name(self):
        return self.make_name("ecr-repo")

    @property
    def ecs_task_role_name(self):
        return self.make_name("ecs-task-role")

    @property
    def ecs_task_execution_role(self):
        return self.make_name("ecs-task-execution-role")

    @property
    def redis_url_secrets_name(self):
        return self.make_secret_name("redis-url")

    @property
    def django_secret_key_secrets_name(self):
        return self.make_secret_name("django-secret-key")

    @property
    def s3_private_bucket_name(self):
        return self.make_name("s3-private")

    @property
    def s3_public_bucket_name(self):
        return self.make_name("s3-public")

    @property
    def s3_whatsapp_audio_bucket(self):
        return self.make_name("s3-whatsapp-audio")

    @property
    def all_inbound_domains(self):
        """Primary email domain plus any extras from EMAIL_INBOUND_DOMAINS, primary first, deduped."""
        seen = set()
        ordered = []
        for d in [self.email_domain, *self.email_inbound_domains]:
            if d and d not in seen:
                ordered.append(d)
                seen.add(d)
        return ordered

    @property
    def anymail_webhook_secret_name(self):
        return self.make_secret_name("anymail-webhook-secret")

    @property
    def slack_workspace_id(self):
        """AWS Chatbot Slack workspace ID, set after authorizing the workspace
        in the AWS Chatbot console (Chatbot > Configure new client > Slack)."""
        return self._config.get("SLACK_WORKSPACE_ID")

    @property
    def slack_alerts_channel_id(self):
        """Slack channel ID (not name) that CloudWatch alarms are posted to."""
        return self._config.get("SLACK_ALERTS_CHANNEL_ID")

    def get_celery_env(self, rds_host, rds_port):
        return self._get_common_env(
            rds_host,
            rds_port,
            DJANGO_DATABASE_USE_POOL="false",
            DJANGO_DATABASE_CONN_MAX_AGE="0",
        )

    def get_django_env(self, rds_host, rds_port):
        env = self._get_common_env(
            rds_host,
            rds_port,
            # requests reach Django via the load balancer only
            RATE_LIMIT_TRUSTED_PROXY_COUNT=self._config.get(
                "RATE_LIMIT_TRUSTED_PROXY_COUNT", "1"
            ),
            RATE_LIMIT_ENFORCE=self._config.get("RATE_LIMIT_ENFORCE", "True"),
        )
        if value := self._config.get("SENTRY_BROWSER_LOADER_KEY"):
            env["SENTRY_BROWSER_LOADER_KEY"] = value
        return env

    def _get_common_env(self, rds_host, rds_port, **extra):
        env_dict = {
            "ACCOUNT_EMAIL_VERIFICATION": "mandatory",
            "AWS_PRIVATE_STORAGE_BUCKET_NAME": self.s3_private_bucket_name,
            "AWS_PUBLIC_STORAGE_BUCKET_NAME": self.s3_public_bucket_name,
            "AWS_S3_REGION": self.region,
            "DJANGO_DATABASE_NAME": self.rds_db_name,
            "DJANGO_DATABASE_HOST": rds_host,
            "DJANGO_DATABASE_PORT": rds_port,
            "DJANGO_DATABASE_SSLMODE": self._config.get(
                "DJANGO_DATABASE_SSLMODE", "require"
            ),
            "DJANGO_EMAIL_BACKEND": "anymail.backends.amazon_ses.EmailBackend",
            "DJANGO_SECURE_SSL_REDIRECT": "false",  # handled by the load balancer
            "DJANGO_SETTINGS_MODULE": "config.settings_production",
            "PORT": str(self.CONTAINER_PORT),
            "USE_S3_STORAGE": "True",
            "WHATSAPP_S3_AUDIO_BUCKET": self.s3_whatsapp_audio_bucket,
            "SENTRY_ENVIRONMENT": self._config.get("SENTRY_ENVIRONMENT", "development"),
            "SENTRY_TRACES_SAMPLE_RATE": self._config.get(
                "SENTRY_TRACES_SAMPLE_RATE", "0"
            ),
            "DJANGO_ALLOWED_HOSTS": self.allowed_hosts,
            "EMAIL_CHANNEL_ALLOWED_DOMAINS": ",".join(self.all_inbound_domains),
            "SYSTEM_AGENT_MODELS_HIGH": self._config.get(
                "SYSTEM_AGENT_MODELS_HIGH", ""
            ),
            "SYSTEM_AGENT_MODELS_LOW": self._config.get("SYSTEM_AGENT_MODELS_LOW", ""),
            "DEFER_PYDANTIC_BUILD": self._config.get("DEFER_PYDANTIC_BUILD", ""),
            **extra,
        }
        optional = [
            "PRIVACY_POLICY_URL",
            "TERMS_URL",
            "ACCEPTABLE_USE_POLICY_URL",
            "SIGNUP_ENABLED",
            "SLACK_BOT_NAME",
            "DJANGO_SERVER_EMAIL",
            "DJANGO_DEFAULT_FROM_EMAIL",
            "TEAM_METADATA_FIELDS",
            "OCS_LANGFUSE_PUBLIC_KEY",
            "OCS_LANGFUSE_HOST",
            "OCS_LANGFUSE_SAMPLE_RATE",
        ]
        for key in optional:
            if value := self._config.get(key):
                env_dict[key] = value
        return env_dict

    def normalize_secret_name(self, name):
        prefix = self.make_secret_name("")
        if not name.startswith(prefix):
            name = self.make_secret_name(name)
        return name

    def get_secret(self, name):
        name = self.normalize_secret_name(name)
        found = [secret for secret in self.get_secrets_list() if secret.name == name]
        if not found:
            raise ValueError(f"Secret not found: {name}")
        return found[0]

    def get_secrets_list(self):
        path = Path(__file__).parent / "secrets.yml"
        with path.open() as f:
            data = yaml.safe_load(f)
        return [
            Secret(
                name=self.make_secret_name(raw["name"]),
                managed=raw.get("managed", False),
                optional=raw.get("optional", False),
            )
            for raw in data["secrets"]
        ]

    def _secret_exists(self, secret_name: str) -> bool:
        """Check if a secret exists in AWS Secrets Manager."""
        try:
            client = boto3.client("secretsmanager", region_name=self.region)
            client.describe_secret(SecretId=secret_name)
            return True
        except client.exceptions.ResourceNotFoundException:
            return False
        except Exception as e:
            # For other errors (permissions, etc), log and return False
            print(f"Warning: Could not check secret {secret_name}: {e}")
            return True  # assume it exists, this will fail cause the deploy to fail if it doesn't exist

    def get_existing_secrets_list(self):
        """Return only secrets that exist in AWS Secrets Manager.

        Skips managed secrets and optional secrets that don't exist.
        """
        secrets = []
        for secret in self.get_secrets_list():
            if secret.managed:
                continue

            # For optional secrets, only include if they exist in AWS Secrets Manager
            if secret.optional:
                if not self._secret_exists(secret.name):
                    print(
                        f"Skipping optional secret {secret.name} (not found in Secrets Manager)"
                    )
                    continue

            secrets.append(secret)
        return secrets


@dataclasses.dataclass
class Secret:
    name: str
    arn: str = ""
    created: datetime | None = None
    last_accessed: datetime | None = None
    last_changed: datetime | None = None
    value: str = ""
    managed: bool = False
    optional: bool = False

    @classmethod
    def from_dict(cls, data):
        created = data.get("CreatedDate")
        accessed = data.get("LastAccessedDate")
        changed = data.get("LastChangedDate")
        return cls(
            arn=data["ARN"],
            name=data["Name"],
            created=datetime.fromisoformat(created) if created else None,
            last_accessed=datetime.fromisoformat(accessed) if accessed else None,
            last_changed=datetime.fromisoformat(changed) if changed else None,
            value=data.get("SecretString"),
        )

    def table_row(self):
        return [
            self.name,
            self.created.ctime() if self.created else "",
            self.last_accessed.ctime() if self.last_accessed else "",
            self.last_changed.ctime() if self.last_changed else "",
        ]

    def __str__(self):
        return f"{self.name}"

    @property
    def env_var(self):
        return self.name.split("/")[-1].upper()
