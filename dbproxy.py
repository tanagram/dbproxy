import json
import logging
import re
from pathlib import Path
from typing import Any, cast

import boto3
from fastmcp import FastMCP, settings as fastmcp_settings
from key_value.aio.stores.filetree import (
    FileTreeStore,
    FileTreeV1CollectionSanitizationStrategy,
    FileTreeV1KeySanitizationStrategy,
)
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict
import psycopg
from psycopg.rows import dict_row
from fastmcp.server.auth.providers.google import GoogleProvider
from starlette.middleware import Middleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send


MCP_PATH = "/mcp"
DEFAULT_GOOGLE_SCOPES = ["openid", "email", "profile"]
RDS_ENDPOINT_REGION_PATTERN = re.compile(
    r"\.(?P<region>[a-z]{2}(?:-gov)?-[a-z]+-\d+)\.rds\.amazonaws\.com(?:\.cn)?$"
)
ACCESS_LOGGER = logging.getLogger("dbproxy.access")
if not ACCESS_LOGGER.handlers:
    access_log_handler = logging.StreamHandler()
    access_log_handler.setLevel(logging.INFO)
    access_log_handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    ACCESS_LOGGER.addHandler(access_log_handler)
ACCESS_LOGGER.setLevel(logging.INFO)
ACCESS_LOGGER.propagate = False

type JsonObject = dict[str, object]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="",
        extra="ignore",
    )

    host: str = "localhost"
    host_name: str = "localhost"
    port: int = 8000
    base_url: str | None = None
    google_client_id: str = Field(
        validation_alias=AliasChoices("GOOGLE_CLIENT_ID", "OAUTH_CLIENT_ID")
    )
    google_client_secret: str = Field(
        validation_alias=AliasChoices("GOOGLE_CLIENT_SECRET", "OAUTH_CLIENT_SECRET")
    )
    google_redirect_path: str | None = Field(
        default=None,
        validation_alias="GOOGLE_REDIRECT_PATH",
    )
    oauth_storage_path: Path = Path.home() / ".dbproxy" / "oauth-proxy"
    database_host: str = Field(validation_alias="DATABASE_HOST")
    database_port: int = Field(default=5432, validation_alias="DATABASE_PORT")
    database_name: str = Field(validation_alias="DATABASE_NAME")
    database_user: str = Field(validation_alias="DATABASE_USER")

    @property
    def resolved_base_url(self) -> str:
        if self.base_url:
            return self.base_url.rstrip("/")

        return f"http://{self.host_name}:{self.port}"

    @property
    def resolved_oauth_storage_path(self) -> Path:
        return self.oauth_storage_path.expanduser().resolve()


settings = Settings()  # ty: ignore[missing-argument]
fastmcp_settings.transport = "http"
fastmcp_settings.host = settings.host
fastmcp_settings.port = settings.port
fastmcp_settings.streamable_http_path = MCP_PATH


def build_client_storage(app_settings: Settings) -> FileTreeStore:
    storage_dir = app_settings.resolved_oauth_storage_path
    storage_dir.mkdir(parents=True, exist_ok=True)
    return FileTreeStore(
        data_directory=storage_dir,
        key_sanitization_strategy=FileTreeV1KeySanitizationStrategy(storage_dir),
        collection_sanitization_strategy=FileTreeV1CollectionSanitizationStrategy(
            storage_dir
        ),
    )


def build_auth(app_settings: Settings) -> GoogleProvider:
    return GoogleProvider(
        client_id=app_settings.google_client_id,
        client_secret=app_settings.google_client_secret,
        base_url=app_settings.resolved_base_url,
        client_storage=build_client_storage(app_settings),
        required_scopes=DEFAULT_GOOGLE_SCOPES,
        redirect_path=app_settings.google_redirect_path,
    )


def resolve_database_region(hostname: str) -> str:
    match = RDS_ENDPOINT_REGION_PATTERN.search(hostname)
    if match is not None:
        return match.group("region")

    raise ValueError(
        "Unable to infer the AWS region from DATABASE_HOST. Use the real RDS "
        "or Aurora endpoint hostname that includes its region."
    )


def generate_database_auth_token(app_settings: Settings) -> str:
    region = resolve_database_region(app_settings.database_host)
    rds_client = boto3.Session().client("rds", region_name=region)
    return rds_client.generate_db_auth_token(
        DBHostname=app_settings.database_host,
        Port=app_settings.database_port,
        DBUsername=app_settings.database_user,
        Region=region,
    )


def get_oauth_subject(scope: Scope) -> str | None:
    user = scope.get("user")
    access_token = getattr(user, "access_token", None)
    claims = getattr(access_token, "claims", None) or {}
    return claims.get("sub") or getattr(access_token, "client_id", None)


def extract_sql_input(body: bytes) -> str | None:
    if not body:
        return None

    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    return find_sql_input(payload)


def find_sql_input(payload: object) -> str | None:
    if isinstance(payload, list):
        for item in payload:
            sql = find_sql_input(item)
            if sql is not None:
                return sql
        return None

    if not isinstance(payload, dict):
        return None

    payload_dict = cast(JsonObject, payload)
    if payload_dict.get("method") != "tools/call":
        return None

    params = payload_dict.get("params")
    if not isinstance(params, dict):
        return None

    params_dict = cast(JsonObject, params)
    if params_dict.get("name") != "execute_sql":
        return None

    arguments = params_dict.get("arguments")
    if not isinstance(arguments, dict):
        return None

    arguments_dict = cast(JsonObject, arguments)
    sql = arguments_dict.get("sql")
    return sql if isinstance(sql, str) else None


class AccessLogMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        status_code = 500
        request_body: list[bytes] = []

        async def receive_wrapper() -> Message:
            message = await receive()
            if message["type"] == "http.request":
                request_body.append(message.get("body", b""))
            return message

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            await send(message)

        try:
            await self.app(scope, receive_wrapper, send_wrapper)
        except Exception:
            self.log_request(scope, 500, b"".join(request_body))
            raise

        self.log_request(scope, status_code, b"".join(request_body))

    def log_request(self, scope: Scope, status_code: int, body: bytes) -> None:
        log_entry = {
            "event": "http_access",
            "method": scope["method"],
            "path": scope["path"],
            "status_code": status_code,
            "oauth_subject": get_oauth_subject(scope),
        }
        sql_input = extract_sql_input(body)
        if sql_input is not None:
            log_entry["sql_input"] = sql_input

        ACCESS_LOGGER.info(json.dumps(log_entry))


class AccessLoggingFastMCP(FastMCP):
    def http_app(
        self, *args: Any, middleware: list[Middleware] | None = None, **kwargs: Any
    ):
        middleware = [*(middleware or []), Middleware(cast(Any, AccessLogMiddleware))]
        return super().http_app(*args, middleware=middleware, **kwargs)


mcp = AccessLoggingFastMCP(
    name="dbproxy",
    instructions=(
        "Authenticated FastMCP server protected by Google OAuth through "
        "FastMCP's OAuth proxy flow. Exposes a single execute_sql tool "
        "against the configured PostgreSQL database."
    ),
    auth=build_auth(settings),
)


@mcp.tool
def execute_sql(sql: str) -> dict[str, object]:
    """Execute SQL against the configured PostgreSQL database."""
    with psycopg.connect(
        host=settings.database_host,
        port=settings.database_port,
        dbname=settings.database_name,
        user=settings.database_user,
        password=generate_database_auth_token(settings),
        sslmode="require",
    ) as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            # This tool intentionally executes caller-provided SQL verbatim.
            cur.execute(cast(Any, sql))
            status = cur.statusmessage

            if cur.description is None:
                return {
                    "status": status,
                    "rowcount": cur.rowcount,
                }

            rows = cur.fetchall()
            return {
                "status": status,
                "rowcount": len(rows),
                "columns": [column.name for column in cur.description],
                "rows": json.loads(json.dumps(rows, default=str)),
            }


app = mcp.http_app(path=MCP_PATH)
