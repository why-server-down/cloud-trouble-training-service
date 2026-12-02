import logging
import asyncio
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

import httpx

from app.core import environments


RETRY_MESSAGE = "틀렸습니다. 다시 시도해 주세요."
SUCCESS_MESSAGE = "미션을 완료했습니다."

# memory_stress 해결로 보는 최소 memory limit. Chaos Mesh 가 64MB 부하를 30초마다 거는 동안
# nginx 포함 peak 가 80MiB 였다(실측). 여유를 두어 96Mi 로 잡는다. 기본값 128Mi 는 통과한다.
MEMORY_STRESS_MIN_LIMIT_BYTES = 96 * 1024 * 1024


@dataclass
class ValidationResult:
    is_resolved: bool
    message: str
    details: dict | None = field(default=None)


class BaseValidationService(ABC):
    """해결 검증 공통 인터페이스.

    environment: 이 검증기가 담당하는 훈련 환경.
    docker/linux 구현체는 후속 브랜치에서 이 클래스를 상속해 추가한다.
    """

    environment: str = environments.KUBERNETES

    @abstractmethod
    async def check_resolution(self, chaos_type: str, namespace: str) -> ValidationResult:
        pass


class MockValidationService(BaseValidationService):
    """Docker 개발 환경용 Mock 구현. debug/resolve 엔드포인트로 수동 해결 트리거."""

    def __init__(self, auto_pass: bool = False, environment: str = environments.KUBERNETES):
        self.environment = environment
        self._auto_pass = auto_pass
        self._resolved_namespaces: set[str] = set()

    async def check_resolution(self, chaos_type: str, namespace: str) -> ValidationResult:
        if self._auto_pass or namespace in self._resolved_namespaces:
            return ValidationResult(
                is_resolved=True,
                message=SUCCESS_MESSAGE,
            )
        return ValidationResult(
            is_resolved=False,
            message=RETRY_MESSAGE,
        )

    def mark_resolved(self, namespace: str):
        self._resolved_namespaces.add(namespace)

    def reset(self, namespace: str):
        self._resolved_namespaces.discard(namespace)


class MissionValidationQueries:
    NGINX_ROLLOUT_HEALTHY = """
        kube_deployment_status_replicas_updated{{namespace="{namespace}",deployment="nginx"}}
          == kube_deployment_spec_replicas{{namespace="{namespace}",deployment="nginx"}}
        and kube_deployment_status_replicas_available{{namespace="{namespace}",deployment="nginx"}}
          == kube_deployment_spec_replicas{{namespace="{namespace}",deployment="nginx"}}
        and kube_deployment_status_replicas_unavailable{{namespace="{namespace}",deployment="nginx"}} == 0
    """

    QUERIES = {
        "pod_failure": NGINX_ROLLOUT_HEALTHY,
        "memory_stress": f"""
            {NGINX_ROLLOUT_HEALTHY}
            and on() (min(kube_pod_container_resource_limits{{
                namespace="{{namespace}}",container="nginx",resource="memory"
            }}) >= {MEMORY_STRESS_MIN_LIMIT_BYTES})
        """,
        "service_misconfig": """
            sum(kube_endpoint_address{
                namespace="{namespace}",endpoint="webapp-svc",ready="true"
            }) > 0
        """,
        # 장애는 readinessProbe 실패다. 예전 쿼리는 Liveness 성공을 셌는데 nginx 에는 livenessProbe 가
        # 없어 고쳐도 통과할 수 없었다. nginx-svc 의 ready 엔드포인트로 본다.
        "network_latency": """
            sum(kube_endpoint_address{
                namespace="{namespace}",endpoint="nginx-svc",ready="true"
            }) > 0
        """,
    }

    @classmethod
    def get_query(cls, chaos_type: str, namespace: str) -> str:
        template = cls.QUERIES.get(chaos_type)
        if not template:
            raise ValueError(f"Unknown chaos_type: {chaos_type}")
        if not re.fullmatch(r"[a-z0-9-]+", namespace):
            raise ValueError("Invalid namespace")
        query = template.replace("{namespace}", namespace)
        return " ".join(query.replace("{{", "{").replace("}}", "}").split())


class PrometheusClient:
    def __init__(self, base_url: str):
        self._base_url = base_url.rstrip("/")

    async def query(self, query: str) -> dict:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(
                f"{self._base_url}/api/v1/query",
                params={"query": query},
            )
            response.raise_for_status()
            return response.json()


class PrometheusValidationService(BaseValidationService):
    def __init__(self, base_url: str):
        self._prometheus = PrometheusClient(base_url)

    async def check_resolution(self, chaos_type: str, namespace: str) -> ValidationResult:
        try:
            query = MissionValidationQueries.get_query(chaos_type, namespace)
            result = await self._prometheus.query(query)
            if self._is_resolved(result):
                return ValidationResult(is_resolved=True, message=SUCCESS_MESSAGE)
        except Exception as e:
            logger.warning(f"[Validation] Prometheus query failed for {chaos_type} in {namespace}: {e}")
        return ValidationResult(is_resolved=False, message=RETRY_MESSAGE)

    @staticmethod
    def _is_resolved(result: dict) -> bool:
        if result.get("status") != "success":
            return False
        values = result.get("data", {}).get("result", [])
        return bool(values) and all(float(item["value"][1]) > 0 for item in values)


class K8sValidationService(BaseValidationService):
    """Kubernetes API를 통해 실제 리소스 상태를 점검하여 장애 해결 여부를 판단"""

    def __init__(self):
        from kubernetes import client, config
        try:
            config.load_incluster_config()
        except Exception:
            try:
                config.load_kube_config()
            except Exception:
                # 로컬에 Kubeconfig가 없는 개발 모드 예외 처리
                pass
        self._client = client
        self._core_api = client.CoreV1Api()
        self._apps_api = client.AppsV1Api()

    @staticmethod
    def _retry() -> ValidationResult:
        return ValidationResult(is_resolved=False, message=RETRY_MESSAGE)

    async def check_resolution(self, chaos_type: str, namespace: str) -> ValidationResult:
        loop = asyncio.get_event_loop()
        try:
            result = await loop.run_in_executor(
                None, lambda: self._check_resolution_sync(chaos_type, namespace)
            )
            if not result.is_resolved:
                return self._retry()
            return result
        except Exception as e:
            logger.warning(f"[Validation] Failed to check {chaos_type} in {namespace}: {e}")
            return self._retry()

    def _check_resolution_sync(self, chaos_type: str, namespace: str) -> ValidationResult:
        check = self._CHECKS.get(chaos_type)
        if check is None:
            return self._retry()
        return check(self, namespace)

    def _check_pod_failure(self, namespace: str) -> ValidationResult:
        try:
            dep = self._apps_api.read_namespaced_deployment(name="nginx", namespace=namespace)
            containers = dep.spec.template.spec.containers
            nginx_container = next((c for c in containers if c.name == "nginx"), None)
            if not nginx_container:
                return self._retry()
            if nginx_container.image == "nginx:wrongtag":
                return self._retry()
        except Exception as e:
            logger.warning(f"[Validation] Failed to inspect deployment in {namespace}: {e}")
            return self._retry()

        try:
            pods = self._core_api.list_namespaced_pod(namespace=namespace, label_selector="app=nginx")
            if not pods.items:
                return self._retry()
            
            for pod in pods.items:
                if pod.status.phase != "Running":
                    return self._retry()
                
                ready_condition = next((c for c in pod.status.conditions if c.type == "Ready"), None)
                if not ready_condition or ready_condition.status != "True":
                    return self._retry()
            
            return ValidationResult(is_resolved=True, message=SUCCESS_MESSAGE)
        except Exception as e:
            logger.warning(f"[Validation] Failed to inspect pods in {namespace}: {e}")
            return self._retry()

    @staticmethod
    def _rollout_complete(dep) -> bool:
        """Deployment 롤아웃이 끝나 모든 replica 가 새 템플릿으로 Ready 인가.

        Pod phase 만 보면 CrashLoopBackOff 도 Running 이라 고치지 않아도 통과했고, 주입 직후
        이전 Pod 가 아직 Ready 인 1~2초 동안 확인해도 통과했다.
        """
        replicas = dep.spec.replicas if dep.spec.replicas is not None else 1
        status = dep.status
        return (
            (status.observed_generation or 0) >= (dep.metadata.generation or 0)
            and (status.updated_replicas or 0) == replicas
            and (status.ready_replicas or 0) == replicas
            and (status.available_replicas or 0) == replicas
            and not status.unavailable_replicas
        )

    def _check_memory_stress(self, namespace: str) -> ValidationResult:
        try:
            dep = self._apps_api.read_namespaced_deployment(name="nginx", namespace=namespace)
            containers = dep.spec.template.spec.containers
            nginx_container = next((c for c in containers if c.name == "nginx"), None)
            if not nginx_container:
                return self._retry()
            
            limits = nginx_container.resources.limits or {}
            memory_limit = limits.get("memory", "")

            if not memory_limit:
                return self._retry()

            from kubernetes.utils import parse_quantity
            # Chaos Mesh 부하(64MB)가 계속 실리므로 그보다 넉넉해야 한다. 예전 기준(> 10Mi)은
            # 주입값 6Mi 만 넘으면 통과했고, Mi 가 아닌 단위(M, Gi 등)는 값을 보지 않았다.
            if parse_quantity(memory_limit) < MEMORY_STRESS_MIN_LIMIT_BYTES:
                return self._retry()
            if not self._rollout_complete(dep):
                return self._retry()
            return ValidationResult(is_resolved=True, message=SUCCESS_MESSAGE)
        except Exception as e:
            logger.warning(f"[Validation] Failed to inspect deployment in {namespace}: {e}")
            return self._retry()

    def _check_service_misconfig(self, namespace: str) -> ValidationResult:
        try:
            svc = self._core_api.read_namespaced_service(name="webapp-svc", namespace=namespace)
            # 정확히 일치해야 한다. 키를 더 붙이면 Pod 를 고르지 못해 Endpoints 가 비어도 통과했다.
            if (svc.spec.selector or {}) != {"app": "webapp"}:
                return self._retry()
            return ValidationResult(is_resolved=True, message=SUCCESS_MESSAGE)
        except Exception as e:
            logger.warning(f"[Validation] Failed to inspect service in {namespace}: {e}")
            return self._retry()

    def _check_network_latency(self, namespace: str) -> ValidationResult:
        # nginx 롤아웃이 끝나 Pod 가 Ready 이고 nginx-svc 에 ready 엔드포인트가 있으면 정상화된 것.
        # 엔드포인트만 보면 주입 직후 이전 Pod 가 빠지기 전이나, 다른 Pod 에 app=nginx 라벨을 붙여도 통과했다.
        try:
            dep = self._apps_api.read_namespaced_deployment(name="nginx", namespace=namespace)
            if not self._rollout_complete(dep):
                return self._retry()
            ep = self._core_api.read_namespaced_endpoints(name="nginx-svc", namespace=namespace)
            for subset in (ep.subsets or []):
                if subset.addresses:
                    return ValidationResult(is_resolved=True, message=SUCCESS_MESSAGE)
            return self._retry()
        except Exception as e:
            logger.warning(f"[Validation] Failed to inspect endpoints in {namespace}: {e}")
            return self._retry()

    # chaos_type → 검증 핸들러 레지스트리. 새 chaos_type 검증은 여기에 등록한다.
    _CHECKS = {
        "pod_failure": _check_pod_failure,
        "memory_stress": _check_memory_stress,
        "service_misconfig": _check_service_misconfig,
        "network_latency": _check_network_latency,
    }

