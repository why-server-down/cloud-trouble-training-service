"""터미널 Tab 자동완성.

후보는 정책이 허용하는 명령과 **세션 네임스페이스** 안의 리소스만 나와야 한다.
클라이언트가 다른 네임스페이스를 가리켜도 그쪽 이름을 조회하지 않는지 확인한다.
"""
import pytest

from app.services.command_validator import KubectlPolicy
from app.services.terminal_completion import complete
from app.services.websocket_handler import WebSocketHandler

NS = "user-1111"


class _Lister:
    def __init__(self, resources):
        self.resources = resources
        self.calls = []

    async def __call__(self, kind, namespace):
        self.calls.append((kind, namespace))
        return self.resources.get(kind, [])


@pytest.fixture
def lister():
    return _Lister({
        "pods": ["nginx-7d87b75dd8-b2jw5", "nginx-574df6669-pbzgh", "sandbox-1092c26509057c49"],
        "deployments": ["nginx", "webapp"],
        "services": ["webapp-svc"],
    })


async def _k8s(line, lister):
    return await complete(line, environment="kubernetes", namespace=NS, list_resources=lister)


class TestKubectlCommands:
    @pytest.mark.asyncio
    async def test_binary(self, lister):
        result = await _k8s("kub", lister)
        assert (result.start, result.candidates) == (0, ["kubectl"])

    @pytest.mark.asyncio
    async def test_subcommands_come_from_policy_allowlist(self, lister):
        result = await _k8s("kubectl ", lister)
        assert result.start == len("kubectl ")
        assert set(result.candidates) == set(KubectlPolicy.ALLOWED_SUBCOMMANDS)
        # 정책이 막는 명령은 후보가 아니다
        assert "exec" not in result.candidates and "apply" not in result.candidates

    @pytest.mark.asyncio
    async def test_subcommand_prefix(self, lister):
        assert (await _k8s("kubectl de", lister)).candidates == ["delete", "describe"]

    @pytest.mark.asyncio
    async def test_resource_types(self, lister):
        result = await _k8s("kubectl get po", lister)
        assert result.start == len("kubectl get ")
        assert result.candidates == ["pod", "pods"]


class TestResourceNames:
    @pytest.mark.asyncio
    async def test_pod_names_after_type(self, lister):
        result = await _k8s("kubectl describe pod nginx-5", lister)
        assert result.candidates == ["nginx-574df6669-pbzgh"]
        assert lister.calls == [("pods", NS)]

    @pytest.mark.asyncio
    async def test_short_alias_type(self, lister):
        assert (await _k8s("kubectl get deploy ", lister)).candidates == ["nginx", "webapp"]

    @pytest.mark.asyncio
    async def test_logs_takes_pod_name_first(self, lister):
        result = await _k8s("kubectl logs ng", lister)
        assert result.candidates == ["nginx-574df6669-pbzgh", "nginx-7d87b75dd8-b2jw5"]

    @pytest.mark.asyncio
    async def test_type_slash_name_form(self, lister):
        result = await _k8s("kubectl rollout restart deployment/we", lister)
        assert result.start == len("kubectl rollout restart ")
        assert result.candidates == ["deployment/webapp"]

    @pytest.mark.asyncio
    async def test_set_image_resource_position(self, lister):
        assert (await _k8s("kubectl set image deployment ng", lister)).candidates == ["nginx"]

    @pytest.mark.asyncio
    async def test_flag_values_are_not_counted_as_positionals(self, lister):
        result = await _k8s("kubectl get -o wide pods ngi", lister)
        assert result.candidates == ["nginx-574df6669-pbzgh", "nginx-7d87b75dd8-b2jw5"]

    @pytest.mark.asyncio
    async def test_namespace_flag_offers_only_own_namespace(self, lister):
        result = await _k8s("kubectl get pods -n ", lister)
        assert result.candidates == [NS]

    @pytest.mark.asyncio
    async def test_events_have_no_names(self, lister):
        assert (await _k8s("kubectl get events ", lister)).candidates == []
        assert lister.calls == []

    @pytest.mark.asyncio
    async def test_create_secret_types(self, lister):
        assert (await _k8s("kubectl create secret g", lister)).candidates == ["generic"]


class TestOtherEnvironments:
    @pytest.mark.asyncio
    async def test_linux_completes_allowed_commands_only(self, lister):
        result = await complete("pk", environment="linux", namespace=NS, list_resources=lister)
        assert result.candidates == ["pkill"]
        # journalctl 은 정책에서 뺀 명령이다
        result = await complete("jour", environment="linux", namespace=NS, list_resources=lister)
        assert result.candidates == []

    @pytest.mark.asyncio
    async def test_linux_arguments_are_not_completed(self, lister):
        result = await complete("cat /tmp/", environment="linux", namespace=NS, list_resources=lister)
        assert result.candidates == []
        assert lister.calls == []

    @pytest.mark.asyncio
    async def test_kubectl_completion_never_runs_for_other_binary(self, lister):
        assert (await _k8s("docker ", lister)).candidates == []


class _Session:
    environment = "kubernetes"
    namespace = NS


class _WebSocket:
    def __init__(self):
        self.sent = []

    async def send_json(self, payload):
        self.sent.append(payload)


class TestWebSocketCompletion:
    @pytest.mark.asyncio
    async def test_uses_session_namespace_and_echoes_request_id(self, lister):
        handler = WebSocketHandler(executor=object(), resource_lister=lister)
        websocket = _WebSocket()

        await handler._handle_complete(
            websocket,
            # 클라이언트가 namespace 를 끼워 보내도 읽지 않는다
            {"type": "complete", "line": "kubectl get pods ", "request_id": 7, "namespace": "kube-system"},
            _Session(),
        )

        assert lister.calls == [("pods", NS)]
        (message,) = websocket.sent
        assert message["type"] == "completion"
        assert message["request_id"] == 7
        assert message["start"] == len("kubectl get pods ")
        assert "sandbox-1092c26509057c49" in message["candidates"]

    @pytest.mark.asyncio
    async def test_non_string_line_is_ignored(self, lister):
        handler = WebSocketHandler(executor=object(), resource_lister=lister)
        websocket = _WebSocket()
        await handler._handle_complete(websocket, {"type": "complete", "line": 3}, _Session())
        assert websocket.sent == []
