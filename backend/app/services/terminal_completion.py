"""터미널 Tab 자동완성.

완성 후보는 **세션의 네임스페이스(서버가 DB 에서 정한 값)** 안 리소스 이름과, 명령 정책이
허용하는 하위 명령만 준다. 정책이 막는 명령을 후보로 보여주면 사용자가 그것을 정답으로
착각한다. 클라이언트는 입력 줄만 보내고 네임스페이스를 고를 수 없다.

토큰은 공백으로만 나눈다. 따옴표 안의 공백까지 해석하지 않는다 — 리소스 이름에는
공백이 없고, 완성이 틀려도 명령 실행 경로(정책 검증)는 그대로라 안전하다.
"""
import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from app.core.environments import DOCKER, KUBERNETES, LINUX
from app.services.command_validator import DockerPolicy, KubectlPolicy, LinuxPolicy

logger = logging.getLogger(__name__)

MAX_LINE_LENGTH = 512
MAX_CANDIDATES = 100

# 정식 이름(복수) → 입력으로 받는 이름들. 후보로는 단수·복수만 보여준다(짧은 별칭은
# 받기만 한다 — 후보에 섞으면 `po`/`pod`/`pods` 가 같이 떠서 공통 접두사가 짧아진다).
RESOURCE_TYPES: dict[str, tuple[str, ...]] = {
    "pods": ("pod", "pods", "po"),
    "deployments": ("deployment", "deployments", "deploy"),
    "services": ("service", "services", "svc"),
    "replicasets": ("replicaset", "replicasets", "rs"),
    "configmaps": ("configmap", "configmaps", "cm"),
    "secrets": ("secret", "secrets"),
    "persistentvolumeclaims": ("persistentvolumeclaim", "persistentvolumeclaims", "pvc"),
    "endpoints": ("endpoints", "ep"),
    "events": ("event", "events", "ev"),
}
_ALIAS_TO_KIND = {alias: kind for kind, aliases in RESOURCE_TYPES.items() for alias in aliases}
_TYPE_CANDIDATES = sorted(
    {alias for aliases in RESOURCE_TYPES.values() for alias in aliases[:2]}
)
# 이름으로 지목할 수 없는 종류
_UNNAMED_KINDS = {"events"}

# 값을 하나 더 받는 플래그. 그 값은 위치 인자로 세지 않는다.
_VALUE_FLAGS = {
    "-n", "--namespace", "-o", "--output", "-l", "--selector", "-c", "--container",
    "--tail", "--since", "-p", "--patch", "--type", "--replicas", "--limits", "--requests",
    "--from-literal", "--from-file", "--timeout", "--to-revision",
}
_OUTPUT_FORMATS = ["json", "name", "wide", "yaml"]

# 하위 명령마다 위치 인자 자리에 무엇이 오는지
_SUBACTIONS = {
    "set": ["env", "image", "resources"],
    "rollout": ["history", "restart", "status", "undo"],
    "create": list(KubectlPolicy.CREATE_ALLOWED_RESOURCES),
}

ResourceLister = Callable[[str, str], Awaitable[list[str]]]


@dataclass
class Completion:
    # 입력 줄에서 바꿀 토큰이 시작하는 위치. 프론트는 line[start:] 를 후보로 바꾼다.
    start: int
    candidates: list[str] = field(default_factory=list)


async def no_resources(kind: str, namespace: str) -> list[str]:
    return []


def _filter(candidates, prefix: str) -> list[str]:
    return sorted({c for c in candidates if c.startswith(prefix)})[:MAX_CANDIDATES]


async def complete(
    line: str,
    *,
    environment: str,
    namespace: str,
    list_resources: ResourceLister = no_resources,
) -> Completion:
    line = line[:MAX_LINE_LENGTH]
    tokens = line.split()
    if not line or line[-1].isspace():
        tokens.append("")
    current = tokens[-1]
    start = len(line) - len(current)
    index = len(tokens) - 1

    if environment == KUBERNETES:
        candidates = await _complete_kubectl(tokens, index, current, namespace, list_resources)
    elif environment == LINUX:
        candidates = _complete_linux(index, current)
    elif environment == DOCKER:
        candidates = _complete_docker(tokens, index, current)
    else:
        candidates = []
    return Completion(start=start, candidates=candidates)


def _complete_linux(index: int, current: str) -> list[str]:
    if index != 0:
        return []
    commands = (
        LinuxPolicy.READ_COMMANDS | LinuxPolicy.FILE_READ_COMMANDS | LinuxPolicy.RECOVERY_COMMANDS
    )
    return _filter(commands, current)


def _complete_docker(tokens: list[str], index: int, current: str) -> list[str]:
    if index == 0:
        return _filter(["docker"], current)
    if tokens[0] != "docker" or index != 1:
        return []
    commands = (
        set(DockerPolicy.READ_COMMANDS)
        | DockerPolicy.RECOVERY_COMMANDS
        | set(DockerPolicy.READ_SUBCOMMANDS)
        | set(DockerPolicy.RECOVERY_SUBCOMMANDS)
        | set(DockerPolicy.CONFIRM_SUBCOMMANDS)
    )
    return _filter(commands, current)


async def _complete_kubectl(
    tokens: list[str],
    index: int,
    current: str,
    namespace: str,
    list_resources: ResourceLister,
) -> list[str]:
    if index == 0:
        return _filter(["kubectl"], current)
    if tokens[0] != "kubectl":
        return []
    if index == 1:
        return _filter(KubectlPolicy.ALLOWED_SUBCOMMANDS, current)

    previous = tokens[index - 1]
    if previous in ("-n", "--namespace"):
        # 다른 네임스페이스는 정책이 거절한다. 자기 것만 보여준다.
        return _filter([namespace], current)
    if previous in ("-o", "--output"):
        return _filter(_OUTPUT_FORMATS, current)
    if current.startswith("-"):
        return []

    subcommand = tokens[1]
    positionals = _positionals(tokens[2:index])
    position = len(positionals)

    async def names(kind_token: str, prefix: str, qualified: str = "") -> list[str]:
        kind = _ALIAS_TO_KIND.get(kind_token)
        if kind is None or kind in _UNNAMED_KINDS:
            return []
        found = await list_resources(kind, namespace)
        return _filter([f"{qualified}{name}" for name in found], f"{qualified}{prefix}")

    # `deployment/ng` 처럼 종류/이름을 한 토큰으로 쓰는 형식
    if "/" in current:
        kind_token, prefix = current.split("/", 1)
        return await names(kind_token, prefix, qualified=f"{kind_token}/")

    if subcommand in ("get", "describe", "delete", "patch", "scale"):
        if position == 0:
            return _filter(_TYPE_CANDIDATES, current)
        if "/" in positionals[0]:
            return []
        return await names(positionals[0], current)

    if subcommand == "explain":
        return _filter(_TYPE_CANDIDATES, current) if position == 0 else []

    if subcommand == "logs":
        return await names("pods", current) if position == 0 else []

    if subcommand in ("set", "rollout"):
        if position == 0:
            return _filter(_SUBACTIONS[subcommand], current)
        if position == 1:
            return _filter(_TYPE_CANDIDATES, current)
        if position == 2 and "/" not in positionals[1]:
            return await names(positionals[1], current)
        return []

    if subcommand == "create":
        if position == 0:
            return _filter(_SUBACTIONS["create"], current)
        if position == 1 and positionals[0] == "secret":
            return _filter(KubectlPolicy.CREATE_SECRET_TYPES, current)
        return []

    return []


def _positionals(tokens: list[str]) -> list[str]:
    result: list[str] = []
    skip_next = False
    for token in tokens:
        if skip_next:
            skip_next = False
            continue
        if token.startswith("-"):
            # `--output=yaml` 처럼 값을 붙여 쓴 경우는 다음 토큰을 건너뛰지 않는다.
            skip_next = "=" not in token and token in _VALUE_FLAGS
            continue
        result.append(token)
    return result


class KubernetesResourceLister:
    """세션 네임스페이스의 리소스 이름을 Kubernetes API 로 읽는다.

    백엔드 자격으로 읽지만 네임스페이스는 호출자가 세션에서 넘긴 값 하나뿐이다.
    실패(권한·타임아웃·클러스터 없음)는 빈 목록으로 돌려 터미널을 막지 않는다.
    """

    TIMEOUT_SECONDS = 2

    def __init__(self):
        self._core = None
        self._apps = None

    def _clients(self):
        if self._core is None:
            from kubernetes import client, config

            try:
                config.load_incluster_config()
            except Exception:
                config.load_kube_config()
            self._core = client.CoreV1Api()
            self._apps = client.AppsV1Api()
        return self._core, self._apps

    def _list_sync(self, kind: str, namespace: str) -> list[str]:
        core, apps = self._clients()
        method = {
            "pods": core.list_namespaced_pod,
            "services": core.list_namespaced_service,
            "configmaps": core.list_namespaced_config_map,
            "secrets": core.list_namespaced_secret,
            "persistentvolumeclaims": core.list_namespaced_persistent_volume_claim,
            "endpoints": core.list_namespaced_endpoints,
            "deployments": apps.list_namespaced_deployment,
            "replicasets": apps.list_namespaced_replica_set,
        }.get(kind)
        if method is None:
            return []
        items = method(namespace, _request_timeout=self.TIMEOUT_SECONDS).items
        return [item.metadata.name for item in items]

    async def __call__(self, kind: str, namespace: str) -> list[str]:
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(None, self._list_sync, kind, namespace)
        except Exception:
            logger.debug("completion lookup failed", extra={"kind": kind}, exc_info=True)
            return []
