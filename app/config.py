from functools import lru_cache

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    ENV: str = "development"
    # Brand: the product name and domain customers see. Change these two to rename the product;
    # the sender, forwarding and support addresses below follow APP_DOMAIN unless set.
    APP_NAME: str = "InvoiceDrift"
    APP_DOMAIN: str = "invoicedrift.com"
    SUPPORT_EMAIL: str = ""  # default: support@<APP_DOMAIN>
    APP_BASE_URL: str = "http://localhost:8000"
    DATABASE_URL: str = "postgresql+psycopg://localhost/invoicedrift"
    JWT_SECRET: str = "change-me"

    AWS_ACCESS_KEY_ID: str = ""
    AWS_SECRET_ACCESS_KEY: str = ""
    AWS_REGION: str = "us-east-1"
    S3_BUCKET: str = "invoicedrift-uploads"

    PARSER_BACKEND: str = "textract"
    MINDEE_API_KEY: str = ""

    STRIPE_SECRET_KEY: str = ""
    STRIPE_PRICE_ID: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""

    POSTMARK_SERVER_TOKEN: str = ""
    POSTMARK_FROM_EMAIL: str = ""  # default: "<APP_NAME> <digest@<APP_DOMAIN>>"
    POSTMARK_INBOUND_USER: str = "postmark"
    POSTMARK_INBOUND_PASSWORD: str = "change-me"
    INBOUND_DOMAIN: str = ""  # default: inbound.<APP_DOMAIN>

    ADMIN_EMAILS: str = ""
    SENTRY_DSN: str = ""

    @field_validator("DATABASE_URL")
    @classmethod
    def _use_psycopg3(cls, v: str) -> str:
        # Render hands out postgres:// or postgresql:// URLs; SQLAlchemy needs the psycopg 3 driver.
        if v.startswith("postgres://"):
            v = "postgresql://" + v[len("postgres://") :]
        if v.startswith("postgresql://"):
            v = "postgresql+psycopg://" + v[len("postgresql://") :]
        return v

    @model_validator(mode="after")
    def _brand_defaults(self) -> "Settings":
        domain = self.APP_DOMAIN.strip().lower()
        self.SUPPORT_EMAIL = self.SUPPORT_EMAIL or f"support@{domain}"
        self.POSTMARK_FROM_EMAIL = self.POSTMARK_FROM_EMAIL or f"{self.APP_NAME} <digest@{domain}>"
        self.INBOUND_DOMAIN = self.INBOUND_DOMAIN or f"inbound.{domain}"
        return self

    def aws_kwargs(self) -> dict:
        """Credentials for boto3 clients. Values from .env never reach os.environ, so pass them;
        empty values fall back to boto3's own lookup (env vars, instance roles)."""
        kw: dict = {"region_name": self.AWS_REGION}
        if self.AWS_ACCESS_KEY_ID and self.AWS_SECRET_ACCESS_KEY:
            kw.update(
                aws_access_key_id=self.AWS_ACCESS_KEY_ID,
                aws_secret_access_key=self.AWS_SECRET_ACCESS_KEY,
            )
        return kw

    @model_validator(mode="after")
    def _no_placeholder_secrets_in_production(self) -> "Settings":
        if self.ENV == "production":
            weak = [
                name
                for name in ("JWT_SECRET", "POSTMARK_INBOUND_PASSWORD")
                if getattr(self, name) in ("", "change-me")
            ]
            if weak:
                raise ValueError(f"Set real values for {', '.join(weak)} in production")
        return self

    @property
    def admin_emails(self) -> set[str]:
        return {e.strip().lower() for e in self.ADMIN_EMAILS.split(",") if e.strip()}

    @property
    def is_production(self) -> bool:
        return self.ENV == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
