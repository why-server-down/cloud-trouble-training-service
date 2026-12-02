"""AI 시나리오 fault type 전체를 실클러스터에서 한 바퀴씩 돈다.

`pytest -m integration` 으로만 돈다. 실제 클러스터와 Chaos Mesh 가 필요하다.

test_environment_matrix 는 고정 미션 10개만 돈다. AI 모드는 그보다 많은 fault type 을
쓰고(compound 포함), 주입은 ScenarioService 와 같은 경로를 탄다.

    ChaosPlanCompiler.compile → FAULT_TYPE_TO_CHAOS_TYPE → injector.inject

검증도 ScenarioService 와 같다. AI 가 만든 룰은 매번 다르므로 룰이 없을 때의 fallback
(`k8s_check_by_fault_type`)과 그 뒤의 불변 조건(`fault_invariants_hold`)을 쓴다.

**복구 명령은 튜터 3단계 준비 답변에 적힌 명령을 그대로 쓴다.** 사용자가 받는 정답이
실제로 장애를 고치는지, 그 명령이 toolbox 명령 정책과 RBAC 을 통과하는지가 함께 확인된다.
"""
import asyncio
import json
import os
import pathlib
import time
import uuid

import pytest
import pytest_asyncio

from app.core import environments
from app.core.config import settings
from app.services.chaos_injector import ChaosMeshInjector
from app.services.chaos_plan import FAULT_TYPE_TO_CHAOS_TYPE, ChaosPlanCompiler
from app.services.command_validator import CommandValidator
from app.services.k8s_setup import get_k8s_setup_service
from app.services.sandbox_service import SandboxService
from app.services.validation_rule_service import ValidationRuleService

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

IMAGE = settings.TRAINING_K8S_IMAGE


def _remove(*paths):
    ops = ",".join('{"op":"remove","path":"' + p + '"}' for p in paths)
    # 튜터 답변과 같이 작은따옴표로 감싼다. 명령 정책이 shlex 로 나누므로 큰따옴표가 보존된다.
    return "kubectl patch deployment nginx --type=json -p='[" + ops + "]'"


C0 = "/spec/template/spec/containers/0"
FIX_IMAGE = "kubectl set image deployment/nginx nginx=" + IMAGE
FIX_SELECTOR = "kubectl patch svc webapp-svc -p '{\"spec\":{\"selector\":{\"app\":\"webapp\"}}}'"

# fault_type → 튜터 3단계 답변의 복구 명령(순서대로). <확인한 정상 이미지> 는 설정 이미지로 채운다.
AI_FAULTS = {
    "image_pull_error": [FIX_IMAGE],
    "crash_loop": [_remove(C0 + "/command")],
    "oom_killed": ["kubectl set resources deployment/nginx --limits=memory=128Mi"],
    "service_selector_mismatch": [FIX_SELECTOR],
    "network_latency": [_remove(C0 + "/readinessProbe")],
    "probe_failure": [_remove(C0 + "/readinessProbe")],
    "configmap_misconfig": [_remove(C0 + "/volumeMounts", "/spec/template/spec/volumes")],
    "liveness_probe_failure": [_remove(C0 + "/livenessProbe")],
    "init_container_failure": [_remove("/spec/template/spec/initContainers")],
    "node_selector_mismatch": [_remove("/spec/template/spec/nodeSelector")],
    "compound_probe_cascade": [FIX_IMAGE, _remove(C0 + "/readinessProbe")],
    "compound_crash_service": [_remove(C0 + "/command"), FIX_SELECTOR],
    "wrong_image_registry": [FIX_IMAGE],
    "secret_ref_missing": ["kubectl create secret generic missing-app-secret --from-literal=key=value"],
    "pvc_unbound": [
        _remove(C0 + "/volumeMounts", "/spec/template/spec/volumes"),
        "kubectl delete pvc nginx-data",
    ],
    "cpu_throttle": ["kubectl set resources deployment/nginx --limits=cpu=100m --requests=cpu=50m"],
}

REPORT_PATH = pathlib.Path(
    os.environ.get(
        "AI_FAULT_REPORT",
        str(pathlib.Path(__file__).resolve().parents[2] / "reports" / "ai_fault_matrix.json"),
    )
)


async def test_matrix_covers_every_kubernetes_ai_fault():
    from app.services.chaos_plan import allowed_fault_types

    legacy = {"pod_failure", "memory_stress", "service_misconfig"}
    assert set(AI_FAULTS) == allowed_fault_types(environments.KUBERNETES) - legacy


async def _resolved(vrs, fault_type, namespace):
    # ScenarioService.check_and_complete 의 mechanical 판정과 같은 순서
    return (
        await vrs.k8s_check_by_fault_type(fault_type, namespace)
        and await vrs.fault_invariants_hold(fault_type, namespace)
    )


async def _await_state(vrs, fault_type, namespace, expected, *, timeout=150, stable=3):
    """기대 상태를 연속 `stable` 번 볼 때까지 기다린다.

    한 번만 보면 장애가 막 반영되는 중이거나(주입 직후) 부하 사이의 순간을 잡는다.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    started = time.perf_counter()
    streak = 0
    while loop.time() < deadline:
        streak = streak + 1 if await _resolved(vrs, fault_type, namespace) == expected else 0
        if streak >= stable:
            return (time.perf_counter() - started) * 1000
        await asyncio.sleep(2)
    pytest.fail(f"{fault_type}: resolved={expected} 를 {timeout}s 안에 {stable}회 연속 보지 못했다")


def _run_user_command(service, sandbox, command):
    validator = CommandValidator()
    result = validator.validate_command(command, sandbox.namespace, environment=environments.KUBERNETES)
    if result.requires_confirmation:
        result = validator.validate_delete(
            command, sandbox.namespace, confirmed=True, environment=environments.KUBERNETES
        )
    assert result.is_valid, "명령 정책이 튜터 정답 명령을 막는다: " + command + " — " + str(result.error)
    output = service.exec_in_sandbox(sandbox, result.argv, check=True)
    return output


@pytest.fixture(scope="module")
def report():
    rows = []
    yield rows
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps({
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "cluster": os.environ.get("BE26_CLUSTER", "docker-desktop"),
        "runs": rows,
    }, indent=2, ensure_ascii=False))
    print("\n[AI fault matrix] 보고서: " + str(REPORT_PATH))


@pytest_asyncio.fixture(scope="module")
async def sandbox():
    service = SandboxService()
    user_id = uuid.uuid4()
    namespace = "user-" + str(user_id)
    await get_k8s_setup_service().setup_user_namespace(namespace)
    made = await service.ensure(user_id=user_id, namespace=namespace, environment=environments.KUBERNETES)
    yield service, made
    try:
        await service.cleanup(made)
        await get_k8s_setup_service().teardown_user_namespace(namespace)
    except Exception as exc:
        print("[AI fault matrix] cleanup 실패: " + namespace + " — " + str(exc))


async def _await_chaos_mesh_oom(injector, chaos_id, namespace, timeout=120):
    """Chaos Mesh 부하가 실제로 들어가 nginx 가 OOMKilled 됐는지 본다.

    검증기는 limit 만으로 미해결을 판정하므로(32Mi < 96Mi) 그것만으로는 Chaos Mesh 가
    동작했는지 알 수 없다. Schedule 이 있고, 컨테이너가 OOMKilled 로 끝난 기록이 있어야 한다.
    """
    schedule = injector._custom_api.get_namespaced_custom_object(
        group=injector.CHAOS_GROUP, version=injector.CHAOS_VERSION,
        namespace=injector.CHAOS_NAMESPACE, plural="schedules", name=chaos_id,
    )
    assert schedule["spec"]["type"] == "StressChaos"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        pods = injector._core_api.list_namespaced_pod(namespace, label_selector="app=nginx").items
        for pod in pods:
            for status in pod.status.container_statuses or []:
                terminated = status.last_state.terminated if status.last_state else None
                if terminated and terminated.reason == "OOMKilled":
                    return
        await asyncio.sleep(3)
    pytest.fail("Chaos Mesh 부하로 nginx 가 OOMKilled 되는 것을 " + str(timeout) + "s 안에 보지 못했다")


async def _wait_baseline(namespace, timeout=150):
    """이전 장애의 revert 가 끝나 nginx 가 정상으로 돌아온 뒤 다음 장애를 넣는다."""
    vrs = ValidationRuleService()
    await _await_state(vrs, "image_pull_error", namespace, True, timeout=timeout, stable=2)


@pytest.mark.parametrize("fault_type", list(AI_FAULTS))
async def test_ai_fault_loop(fault_type, sandbox, report):
    service, made = sandbox
    namespace = made.namespace
    await _wait_baseline(namespace)

    scenario = {"fault": {"type": fault_type, "target": {"kind": "Deployment", "name": "nginx"}}}
    plan = ChaosPlanCompiler().compile(scenario, namespace, environments.KUBERNETES)
    chaos_type = FAULT_TYPE_TO_CHAOS_TYPE.get(plan.fault_type, plan.fault_type)

    injector = ChaosMeshInjector()
    vrs = ValidationRuleService()
    injected = await injector.inject(chaos_type, namespace)
    assert injected.success, fault_type + " 주입 실패: " + injected.message
    try:
        detect_ms = await _await_state(vrs, fault_type, namespace, False)
        if chaos_type == "memory_stress":
            await _await_chaos_mesh_oom(injector, injected.chaos_id, namespace)
        for command in AI_FAULTS[fault_type]:
            _run_user_command(service, made, command)
        resolve_ms = await _await_state(vrs, fault_type, namespace, True)
    finally:
        reverted = await injector.revert(injected.chaos_id, namespace)
    assert reverted is True

    report.append({
        "fault_type": fault_type,
        "chaos_type": chaos_type,
        "plan_steps": [s.kind + ":" + s.resource for s in plan.steps],
        "user_recovery": AI_FAULTS[fault_type],
        "detect_ms": round(detect_ms, 1),
        "resolve_ms": round(resolve_ms, 1),
    })
