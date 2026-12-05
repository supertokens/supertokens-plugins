from __future__ import annotations

import time
from contextlib import ExitStack
from ipaddress import ip_network
from os import environ
from typing import Any, Callable, Dict, Literal, Optional
from uuid import uuid4

environ["SUPERTOKENS_ENV"] = "testing"

import httpx
import pytest
from docker.errors import APIError, NotFound
from docker.types import IPAMConfig, IPAMPool
from fastapi import FastAPI
from fastapi.testclient import TestClient
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network
from testcontainers.core.waiting_utils import WaitStrategy, WaitStrategyTarget

from supertokens_python import (
    InputAppInfo,
    Supertokens,
    SupertokensConfig,
    SupertokensExperimentalConfig,
    init as supertokens_init,
)
from supertokens_python.framework.fastapi import get_middleware
from supertokens_python.ingredients.emaildelivery.types import (
    EmailDeliveryConfig,
    EmailDeliveryInterface,
)
from supertokens_python.process_state import ProcessState
from supertokens_python.recipe import accountlinking, emailverification, passwordless, session, thirdparty, usermetadata
from supertokens_python.recipe.accountlinking.recipe import AccountLinkingRecipe
from supertokens_python.recipe.dashboard import DashboardRecipe
from supertokens_python.recipe.emailpassword import EmailPasswordRecipe
from supertokens_python.recipe.emailverification import EmailVerificationRecipe
from supertokens_python.recipe.jwt import JWTRecipe
from supertokens_python.recipe.multifactorauth.recipe import MultiFactorAuthRecipe
from supertokens_python.recipe.multitenancy.recipe import MultitenancyRecipe
from supertokens_python.recipe.oauth2provider import OAuth2ProviderRecipe
from supertokens_python.recipe.openid import OpenIdRecipe
from supertokens_python.recipe.passwordless.recipe import PasswordlessRecipe
from supertokens_python.recipe.saml.recipe import SAMLRecipe
from supertokens_python.recipe.session import SessionRecipe
from supertokens_python.recipe.thirdparty import ProviderClientConfig, ProviderConfig, ProviderInput, ThirdPartyRecipe
from supertokens_python.recipe.thirdparty.provider import Provider
from supertokens_python.recipe.totp import TOTPRecipe
from supertokens_python.recipe.usermetadata import UserMetadataRecipe
from supertokens_python.recipe.userroles import UserRolesRecipe
from supertokens_python.recipe.webauthn.recipe import WebauthnRecipe

from supertokens_rownd import init as rownd_init
from supertokens_rownd.errors import RowndPluginError
from supertokens_rownd.types import RowndPluginConfig


ACCOUNT_LINKING_TEST_LICENSE = (
    "N2uEOdEzd1XZZ5VBSTGYaM7Ia4s8wAqRWFAxLqTYrB6GQ="
    "vssOLo3c=PkFgcExkaXs=IA-d9UWccoNKsyUgNhOhcKtM1bjC5OLrYRpTAgN-2EbKYsQGGQRQHuUN4EO1V"
)


class MockRowndClient:
    def __init__(self) -> None:
        self.user_id = "rownd-user"
        self.user_info: Optional[Dict[str, Any]] = {
            "data": {"user_id": self.user_id, "email": "rownd-user@example.com"},
            "verified_data": {"email": True},
            "meta": {"created": "2026-01-01T00:00:00.000Z"},
        }
        self.validate_error: Optional[Exception] = None
        self.fetch_error: Optional[Exception] = None

    async def validate_token(self, token: str) -> str:
        if self.validate_error is not None:
            raise self.validate_error
        return self.user_id

    async def fetch_user_info(self, user_id: str) -> Dict[str, Any]:
        user_info = await self.fetch_optional_user_info(user_id)
        if user_info is None:
            raise RowndPluginError("User not found in Rownd")
        return user_info

    async def fetch_optional_user_info(self, user_id: str) -> Optional[Dict[str, Any]]:
        if self.fetch_error is not None:
            raise self.fetch_error
        return self.user_info


class CapturingEmailDelivery(EmailDeliveryInterface[Any]):
    def __init__(self, links: list[str]) -> None:
        self.links = links

    async def send_email(self, template_vars: Any, user_context: Dict[str, Any]) -> None:
        link = getattr(template_vars, "email_verify_link", None) or getattr(
            template_vars, "url_with_link_code", None
        )
        if isinstance(link, str):
            self.links.append(link)


class PersistentCore:
    def __init__(self, core: DockerContainer, url: str):
        self.core = core
        self.url = url

    def restart(self) -> str:
        self.core.get_wrapped_container().restart()
        self.url = "http://%s:%s" % (
            self.core.get_container_host_ip(),
            self.core.get_exposed_port(3567),
        )
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                if httpx.get(self.url + "/hello", timeout=2).status_code == 200:
                    return self.url
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        raise RuntimeError("Test-owned Core did not restart")


class TestClientWithNoCookieJar(TestClient):
    def request(self, *args: Any, **kwargs: Any):  # type: ignore[no-untyped-def]
        self.cookies.clear()
        return super().request(*args, **kwargs)  # type: ignore[no-any-return]


class LogMessageWaitStrategy(WaitStrategy):
    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def wait_until_ready(self, container: WaitStrategyTarget) -> None:
        def has_message() -> bool:
            stdout, stderr = container.get_logs()
            logs = stdout.decode(errors="ignore") + stderr.decode(errors="ignore")
            return self.message in logs

        if not self._poll(has_message):
            raise TimeoutError("Timed out waiting for log message: %s" % self.message)


def start_container(container_factory: Callable[[], DockerContainer]) -> DockerContainer:
    for attempt in range(3):
        name = "rownd-tests-%s" % uuid4().hex
        container = container_factory().with_name(name)
        try:
            container.start()
            return container
        except Exception as error:
            # Docker's run() can create the container then fail before testcontainers
            # receives its handle. A unique name lets us remove only our attempt.
            client = container.get_docker_client().client
            try:
                try:
                    failed_container = client.containers.get(name)
                except NotFound:
                    pass
                else:
                    failed_container.remove(force=True, v=True)
            finally:
                client.close()

            explanation = str(getattr(error, "explanation", "")).lower()
            port_collision = isinstance(error, APIError) and (
                "failed to set up container networking" in explanation
                or "driver failed programming external connectivity" in explanation
            ) and (
                "address already in use" in explanation
                or "port is already allocated" in explanation
            )
            if not port_collision or attempt == 2:
                raise
    raise AssertionError("Unreachable")


@pytest.fixture(scope="session")
def persistent_core():
    # Shared daemons may exhaust Docker's default pools. Parallel runs need
    # distinct, operator-selected subnets that do not overlap host/VPN routes.
    subnet = environ.get("ROWND_TEST_DOCKER_SUBNET")
    network_options = {}
    if subnet:
        network_options["ipam"] = IPAMConfig(pool_configs=[IPAMPool(subnet=str(ip_network(subnet)))])
    network = Network(docker_network_kw=network_options)
    with ExitStack() as cleanup:
        # Network has no public close method; its context manager only removes
        # the network, leaving the Docker client open even when create fails.
        cleanup.callback(network._docker.client.close)
        network.create()
        cleanup.callback(network.remove)
        postgres = start_container(
            lambda: DockerContainer("postgres:14")
            .with_network(network)
            .with_network_aliases("postgres")
            .with_env("POSTGRES_USER", "supertokens")
            .with_env("POSTGRES_PASSWORD", "somepassword")
            .with_env("POSTGRES_DB", "supertokens")
            .waiting_for(LogMessageWaitStrategy("database system is ready to accept connections").with_startup_timeout(60))
        )
        cleanup.callback(postgres.stop)

        core = start_container(
            lambda: DockerContainer("supertokens/supertokens-postgresql:12.0.10")
            .with_network(network)
            .with_env(
                "POSTGRESQL_CONNECTION_URI",
                "postgresql://supertokens:somepassword@postgres:5432/supertokens",
            )
            .with_exposed_ports(3567)
        )
        cleanup.callback(core.stop)
        url = "http://%s:%s" % (core.get_container_host_ip(), core.get_exposed_port(3567))
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                if httpx.get(url + "/hello", timeout=2.0).status_code == 200:
                    license_response = httpx.put(
                        url + "/ee/license",
                        json={"licenseKey": ACCOUNT_LINKING_TEST_LICENSE},
                        timeout=2.0,
                    )
                    license_response.raise_for_status()
                    yield PersistentCore(core, url)
                    return
            except Exception:
                time.sleep(0.5)
        raise RuntimeError("SuperTokens Core container did not become ready")


@pytest.fixture
def core_url(persistent_core: PersistentCore):
    return persistent_core.url


@pytest.fixture(scope="session")
def memory_core_url():
    core = None
    try:
        core = start_container(
            lambda: DockerContainer("supertokens/supertokens-postgresql").with_exposed_ports(3567)
        )
        url = "http://%s:%s" % (core.get_container_host_ip(), core.get_exposed_port(3567))
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                if httpx.get(url + "/hello", timeout=2.0).status_code == 200:
                    yield url
                    return
            except Exception:
                time.sleep(0.5)
        raise RuntimeError("SuperTokens in-memory Core container did not become ready")
    finally:
        if core is not None:
            core.stop()


@pytest.fixture(autouse=True)
def reset_supertokens():
    reset_st()
    yield
    reset_st()


@pytest.fixture
def rownd_client() -> MockRowndClient:
    return MockRowndClient()


def make_client(
    core_url: str,
    rownd_client: MockRowndClient,
    plugin_config: Optional[Dict[str, Any]] = None,
    enable_email_verification: bool = False,
    email_verification_mode: Literal["OPTIONAL", "REQUIRED"] = "OPTIONAL",
    email_verification_links: Optional[list[str]] = None,
    enable_email_password: bool = False,
    provider_override: Optional[Callable[[Provider], Provider]] = None,
    passwordless_links: Optional[list[str]] = None,
    raise_server_exceptions: bool = False,
    api_domain: str = "http://testserver",
    configure_account_linking: bool = False,
    enable_user_roles: bool = False,
    enable_totp: bool = False,
) -> TestClientWithNoCookieJar:
    app = FastAPI()
    app.add_middleware(get_middleware())

    effective_plugin_config = {
        "rownd_app_key": "test-key", "rownd_app_secret": "test-secret", **(plugin_config or {}),
    }
    if enable_email_verification and "app_config" not in effective_plugin_config:
        effective_plugin_config["app_config"] = {"signInMethods": [{"method": "email"}]}
    rownd_config = RowndPluginConfig(
        api_base_path="/auth",
        api_domain=api_domain,
        app_name="Test App",
        rownd_client=rownd_client,
        **effective_plugin_config,
    )

    async def default_linking(*_):
        from supertokens_python.recipe.accountlinking.types import ShouldNotAutomaticallyLink

        return ShouldNotAutomaticallyLink()

    recipes = [
        accountlinking.init(should_do_automatic_account_linking=default_linking if configure_account_linking else None),
        session.init(anti_csrf="NONE"),
        usermetadata.init(),
        passwordless.init(
            contact_config=passwordless.ContactEmailOrPhoneConfig(),
            flow_type="MAGIC_LINK",
            email_delivery=EmailDeliveryConfig(
                service=CapturingEmailDelivery(
                    passwordless_links if passwordless_links is not None else []
                )
            ),
        ),
        thirdparty.init(
            sign_in_and_up_feature=thirdparty.SignInAndUpFeature(
                providers=[
                    ProviderInput(
                        config=ProviderConfig(
                            third_party_id="google",
                            clients=[ProviderClientConfig(client_id="test", client_secret="test")],
                        ),
                        override=provider_override,
                    ),
                    ProviderInput(
                        config=ProviderConfig(
                            third_party_id="apple",
                            clients=[ProviderClientConfig(client_id="test", client_secret="test")],
                        ),
                        override=provider_override,
                    ),
                ]
            )
        ),
    ]
    if enable_email_verification:
        recipes.insert(
            4,
            emailverification.init(
                mode=email_verification_mode,
                email_delivery=(
                    EmailDeliveryConfig(service=CapturingEmailDelivery(email_verification_links))
                    if email_verification_links is not None
                    else None
                ),
            ),
        )
    if enable_email_password:
        from supertokens_python.recipe import emailpassword

        recipes.append(emailpassword.init())
    if enable_user_roles:
        from supertokens_python.recipe import userroles

        recipes.append(userroles.init())
    if enable_totp:
        from supertokens_python.recipe import multifactorauth, totp

        recipes.extend([multifactorauth.init(), totp.init()])

    supertokens_init(
        app_info=InputAppInfo(
            app_name="Test App",
            api_domain=api_domain,
            website_domain="http://website.example.com",
            api_base_path="/auth",
        ),
        framework="fastapi",
        supertokens_config=SupertokensConfig(core_url),
        recipe_list=recipes,
        experimental=SupertokensExperimentalConfig(plugins=[rownd_init(rownd_config)]),
    )

    return TestClientWithNoCookieJar(
        app, raise_server_exceptions=raise_server_exceptions, base_url=api_domain
    )


def auth_headers(access_token: str) -> Dict[str, str]:
    return {
        "Authorization": "Bearer %s" % access_token,
        "rid": "session",
        "fdi-version": "1.18",
        "st-auth-mode": "header",
    }


def session_headers() -> Dict[str, str]:
    return {"rid": "session", "fdi-version": "1.18", "st-auth-mode": "header"}


def reset_st() -> None:
    ProcessState.get_instance().reset()
    Supertokens.reset()
    SessionRecipe.reset()
    EmailPasswordRecipe.reset()
    EmailVerificationRecipe.reset()
    ThirdPartyRecipe.reset()
    PasswordlessRecipe.reset()
    JWTRecipe.reset()
    UserMetadataRecipe.reset()
    UserRolesRecipe.reset()
    DashboardRecipe.reset()
    MultitenancyRecipe.reset()
    AccountLinkingRecipe.reset()
    MultiFactorAuthRecipe.reset()
    TOTPRecipe.reset()
    OpenIdRecipe.reset()
    OAuth2ProviderRecipe.reset()
    SAMLRecipe.reset()
    WebauthnRecipe.reset()
