"""Kubernetes 미션 장애와 검증이 실클러스터에서 맞게 동작한다 (실클러스터 E2E 에서 찾은 결함).

- memory_stress: limit 을 낮추고 Chaos Mesh Schedule 이 StressChaos 를 반복해서 건다.
  StressChaos 한 번은 컨테이너가 OOMKilled 로 재시작되면 다시 들어가지 않아 증상이 1회로 끝났다.
  Chaos Mesh 가 없는 클러스터에서는 limit 을 건드리기 전에 실패해야 한다.
- memory_stress·network_latency 검증: Pod phase·엔드포인트만 봐서 CrashLoopBackOff 나 주입 직후
  상태도 통과했다. 롤아웃이 끝나 모든 replica 가 Ready 여야 통과한다.
- service_misconfig 검증: selector 에 키를 더 붙여 Endpoints 가 비어도 통과했다.
- cpu_throttle(AI 모드): httpGet / 검사는 CPU 1m 으로도 바로 통과해 주입 직후 Ready 가 됐다.
"""
import inspect
from types import SimpleNamespace as NS

import pytest
from kubernetes.client.rest import ApiException

from app.services.chaos_injector import (
    CPU_DEMAND_PROBE_COMMAND, MEMORY_STRESS_LIMIT, MEMORY_STRESS_SIZE, ChaosMeshInjector,
)
from app.services import scenario_service as scenario_module
from app.services.validation_rule_service import ValidationRuleService
from app.services.validation_service import K8sValidationService


class _NoCustomObjects:
    def __getattr__(self, name):
        raise AssertionError("이 장애는 Chaos Mesh CR 에 의존하면 안 된다")


class _CustomObjects:
    """Chaos Mesh CR 호출을 기록한다. missing=True 면 CRD 가 없는 클러스터처럼 404 를 낸다."""

    def __init__(self, calls, *, missing=False):
        self._calls = calls
        self._missing = missing

    def create_namespaced_custom_object(self, **kwargs):
        if self._missing:
            raise ApiException(status=404)
        self._calls.append(("create", kwargs))

    def delete_namespaced_custom_object(self, **kwargs):
        self._calls.append(("delete", kwargs))
        if self._missing:
            raise ApiException(status=404)


def _injector(custom_api=None):
    injector = ChaosMeshInjector.__new__(ChaosMeshInjector)
    patches = []
    injector._apps_api = NS(patch_namespaced_deployment=lambda name, namespace, body: patches.append(body))
    injector._custom_api = custom_api or _NoCustomObjects()
    return injector, patches


def _container(patch):
    return patch["spec"]["template"]["spec"]["containers"][0]


def test_memory_stress_inject_schedules_stress_on_nginx_only_then_lowers_limit():
    calls = []
    injector, patches = _injector(_CustomObjects(calls))
    injector._apply_stress_chaos("memory-stress-1", "user-1")

    (op, kwargs), = calls
    assert op == "create"
    assert kwargs["plural"] == "schedules"
    assert kwargs["namespace"] == injector.CHAOS_NAMESPACE
    body = kwargs["body"]
    assert body["kind"] == "Schedule"
    assert body["metadata"]["name"] == "memory-stress-1"
    stress = body["spec"]["stressChaos"]
    # 같은 네임스페이스의 toolbox Pod 까지 부하를 받으면 사용자 터미널이 죽는다.
    assert stress["selector"] == {"namespaces": ["user-1"], "labelSelectors": {"app": "nginx"}}
    assert stress["stressors"]["memory"]["size"] == MEMORY_STRESS_SIZE

    container = _container(patches[-1])
    assert container["resources"]["limits"] == {"memory": MEMORY_STRESS_LIMIT}
    assert "command" not in container


def test_memory_stress_fails_before_touching_limit_without_chaos_mesh():
    injector, patches = _injector(_CustomObjects([], missing=True))

    with pytest.raises(RuntimeError, match="Chaos Mesh"):
        injector._apply_stress_chaos("memory-stress-1", "user-1")
    assert patches == []


def test_memory_stress_revert_deletes_schedule_and_restores_limit():
    calls = []
    injector, patches = _injector(_CustomObjects(calls))
    injector._revert_memory_stress("memory-stress-1", "user-1")

    (op, kwargs), = calls
    assert op == "delete"
    assert (kwargs["plural"], kwargs["name"]) == ("schedules", "memory-stress-1")
    container = _container(patches[-1])
    assert container["command"] is None
    assert container["resources"]["limits"] == {"memory": "128Mi"}


def test_memory_stress_revert_succeeds_when_schedule_is_already_gone():
    # 서버 재시작 뒤 정리·롤백 경로에서 Schedule 이 이미 없을 수 있다. limit 복구는 계속돼야 한다.
    injector, patches = _injector(_CustomObjects([], missing=True))
    injector._revert_memory_stress("memory-stress-1", "user-1")

    assert _container(patches[-1])["resources"]["limits"] == {"memory": "128Mi"}


def test_cpu_throttle_probe_spends_cpu_so_the_tiny_limit_shows():
    injector, patches = _injector()
    injector._apply_cpu_throttle("cpu-throttle-1", "user-1")

    container = _container(patches[-1])
    assert container["resources"]["limits"] == {"cpu": "1m"}
    probe = container["readinessProbe"]
    assert probe["exec"]["command"] == CPU_DEMAND_PROBE_COMMAND
    assert "httpGet" not in probe
    assert probe["timeoutSeconds"] == 1


def _deployment(*, limit="128Mi", updated=1, ready=1, available=1, unavailable=None):
    container = NS(name="nginx", image="nginx:1.29", resources=NS(limits={"memory": limit}))
    return NS(
        metadata=NS(generation=3),
        spec=NS(replicas=1, template=NS(spec=NS(containers=[container]))),
        status=NS(
            observed_generation=3, updated_replicas=updated, ready_replicas=ready,
            available_replicas=available, unavailable_replicas=unavailable,
        ),
    )


def _validator(*, deployment=None, endpoints=None, selector=None):
    validator = K8sValidationService.__new__(K8sValidationService)
    validator._apps_api = NS(read_namespaced_deployment=lambda name, namespace: deployment)
    validator._core_api = NS(
        read_namespaced_endpoints=lambda name, namespace: endpoints,
        read_namespaced_service=lambda name, namespace: NS(spec=NS(selector=selector)),
    )
    return validator


def test_memory_stress_needs_finished_rollout_not_just_raised_limit():
    # limit 은 올렸지만 새 Pod 가 아직 반복 종료 중(unavailable 1)이면 통과하지 않는다.
    crashing = _validator(deployment=_deployment(limit="128Mi", ready=0, available=0, unavailable=1))
    assert not crashing._check_memory_stress("user-1").is_resolved

    healthy = _validator(deployment=_deployment(limit="128Mi"))
    assert healthy._check_memory_stress("user-1").is_resolved


@pytest.mark.parametrize("limit, resolved", [
    (MEMORY_STRESS_LIMIT, False),
    ("64Mi", False),    # 64MB 부하를 버티지 못한다
    ("100M", False),    # 95.4Mi. 예전 파서는 단위 M 을 보지 않았다
    ("96Mi", True),
    ("128Mi", True),
    ("1Gi", True),
])
def test_memory_stress_limit_must_hold_the_chaos_mesh_load(limit, resolved):
    # 부하 사이에 Pod 가 잠깐 Ready 가 되므로 롤아웃 상태만으로는 고쳤는지 알 수 없다.
    validator = _validator(deployment=_deployment(limit=limit))
    assert validator._check_memory_stress("user-1").is_resolved is resolved


def test_network_latency_ignores_endpoints_while_rollout_is_unfinished():
    endpoints = NS(subsets=[NS(addresses=[NS(ip="10.0.0.1")])])
    # 주입 직후: 이전 Pod 가 아직 엔드포인트에 있지만 새 Pod 는 NotReady.
    just_injected = _validator(deployment=_deployment(updated=1, ready=0, available=0, unavailable=1), endpoints=endpoints)
    assert not just_injected._check_network_latency("user-1").is_resolved

    fixed = _validator(deployment=_deployment(), endpoints=endpoints)
    assert fixed._check_network_latency("user-1").is_resolved


def test_service_selector_must_match_exactly():
    assert not _validator(selector={"app": "webapp", "tier": "web"})._check_service_misconfig("user-1").is_resolved
    assert _validator(selector={"app": "webapp"})._check_service_misconfig("user-1").is_resolved


# --- AI 시나리오: 어떤 룰로 통과했든 memory limit 이 부하를 버텨야 한다 ---


@pytest.fixture
def k8s_deployment(monkeypatch):
    """_run_k8s 가 클러스터 대신 주어진 Deployment 를 읽게 한다."""
    import kubernetes

    state = {}
    monkeypatch.setattr(kubernetes.config, "load_incluster_config", lambda: None)
    monkeypatch.setattr(kubernetes.client, "CoreV1Api", lambda: None)
    monkeypatch.setattr(
        kubernetes.client, "AppsV1Api",
        lambda: NS(read_namespaced_deployment=lambda name, namespace: state["deployment"]),
    )
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("limit, holds", [
    (MEMORY_STRESS_LIMIT, False),
    ("100M", False),
    ("128Mi", True),
])
async def test_oom_fault_invariant_requires_limit_that_holds_the_load(k8s_deployment, limit, holds):
    k8s_deployment["deployment"] = _deployment(limit=limit)
    vrs = ValidationRuleService()
    assert await vrs.fault_invariants_hold("oom_killed", "user-1") is holds
    assert await vrs.fault_invariants_hold("memory_stress", "user-1") is holds


@pytest.mark.asyncio
async def test_fault_types_without_invariant_are_not_blocked():
    assert await ValidationRuleService().fault_invariants_hold("image_pull_error", "user-1") is True


def test_scenario_completion_is_decided_by_fault_check_not_ai_rules():
    """AI 룰은 기록만 하고, 완료는 주입한 장애 타입의 검증이 정한다."""
    source = inspect.getsource(scenario_module.ScenarioService.check_and_complete)
    rules = source.index("check_rules")
    decided = source.index("resolved = await self._fault_resolved")
    advisory = source.index("get_validation_agent")
    assert rules < decided < advisory
    assert "k8s_check_by_fault_type" not in source  # fallback 이 아니라 _fault_resolved 가 정한다


class _VRS:
    def __init__(self, check, invariant):
        self.calls = []
        self._check, self._invariant = check, invariant

    async def k8s_check_by_fault_type(self, fault_type, namespace):
        self.calls.append("check")
        return self._check

    async def fault_invariants_hold(self, fault_type, namespace):
        self.calls.append("invariant")
        return self._invariant


def _scenario_service(vrs=None, validation_for=None):
    return scenario_module.ScenarioService(
        injector_for=None, scoring_service=None, validation_rule_service=vrs,
        validation_for=validation_for,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("check, invariant, resolved", [
    (True, True, True), (True, False, False), (False, True, False),
])
async def test_kubernetes_ai_fault_needs_fault_check_and_invariant(check, invariant, resolved):
    service = _scenario_service(vrs=_VRS(check, invariant))
    scenario = NS(environment="kubernetes", fault_type="oom_killed")
    assert await service._fault_resolved(scenario, "user-1") is resolved


@pytest.mark.asyncio
@pytest.mark.parametrize("environment, fault_type", [
    ("docker", "docker_network_disconnect"),
    ("linux", "linux_process_flood"),
])
async def test_sandbox_ai_fault_uses_the_environment_validator(environment, fault_type):
    # 예전에는 K8s 전용 fallback 만 있어 docker/linux AI 시나리오가 영영 완료되지 않았다.
    seen = {}

    class _Validator:
        async def check_resolution(self, chaos_type, namespace):
            seen.update(chaos_type=chaos_type, namespace=namespace)
            return NS(is_resolved=True)

    def validation_for(env):
        seen["environment"] = env
        return _Validator()

    service = _scenario_service(validation_for=validation_for)
    scenario = NS(environment=environment, fault_type=fault_type)
    assert await service._fault_resolved(scenario, "user-1") is True
    assert seen == {"environment": environment, "chaos_type": fault_type, "namespace": "user-1"}


def test_scenario_service_is_wired_with_environment_validators():
    from app.services import service_factory

    service = service_factory.create_scenario_service()
    assert service._validation_for is service_factory.create_validation_service


def test_ai_oom_plan_records_the_chaos_mesh_injection_that_actually_runs():
    from app.services.chaos_plan import ChaosPlanCompiler

    # AI 가 준 memory_limit 은 주입기가 쓰지 않는다. 계획 기록이 실제 주입과 같아야 한다.
    scenario = {"fault": {"type": "oom_killed", "target": {"name": "nginx"}, "parameters": {"memory_limit": "6Mi"}}}
    plan = ChaosPlanCompiler().compile(scenario, "user-1")

    schedule, patch = plan.steps
    assert (schedule.kind, schedule.resource) == ("chaos_mesh_create", "schedule")
    assert schedule.spec["selector"] == {"namespaces": ["user-1"], "labelSelectors": {"app": "nginx"}}
    limits = patch.patch["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]
    assert limits == {"memory": MEMORY_STRESS_LIMIT}
    assert [s.kind for s in plan.rollback] == ["chaos_mesh_delete", "k8s_patch"]
