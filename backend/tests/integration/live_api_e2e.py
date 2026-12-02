"""실서버 API E2E: 가입 → 고정 미션 전부 → AI 시나리오(실제 LLM) 전부.

사용자와 같은 경로(REST + WebSocket 터미널)만 쓴다. pytest 가 수집하지 않는다(파일명이 test_ 로
시작하지 않는다). 서버를 실제 구성으로 띄운 뒤 직접 실행한다.

    docker compose up -d postgres qdrant && (cd backend && alembic upgrade head)
    CHAOS_BACKEND=chaos_mesh VALIDATION_BACKEND=k8s AI_BACKEND=gemini \
      DEMO_UNLOCK_AI_SCENARIOS=true uvicorn app.main:app --port 8000
    python tests/integration/live_api_e2e.py reports/live_api_e2e.json

환경마다 고정 미션을 잠금 순서대로 풀고, AI 시나리오를 4난이도씩 생성한다. 각 장애는
주입 직후 미해결인지 먼저 확인하고, 튜터 3단계 답변의 복구 명령을 터미널로 친 뒤 완료를 기다린다.
AI fault_type 은 응답에 없으므로 generated_scenarios 테이블에서 읽는다(docker compose 의 postgres).

이 도구로 찾은 결함(2026-12-02): docker/linux AI 시나리오가 정답을 쳐도 완료되지 않았다,
LLM 이 만든 검증 룰이 장애 대상이 아닌 webapp 을 봤다(#187).
"""
import asyncio
import json
import subprocess
import sys
import time
import uuid

import httpx
import websockets

import os
import pathlib

BASE = os.environ.get("E2E_BASE", "http://localhost:8000")
WS = BASE.replace("http", "ws", 1)
IMAGE = os.environ.get("TRAINING_K8S_IMAGE", "nginx:1.29")
REPO = pathlib.Path(__file__).resolve().parents[3]


def _remove(*paths):
    ops = ",".join('{"op":"remove","path":"' + p + '"}' for p in paths)
    return "kubectl patch deployment nginx --type=json -p='[" + ops + "]'"


C0 = "/spec/template/spec/containers/0"
FIX_IMAGE = "kubectl set image deployment/nginx nginx=" + IMAGE
FIX_SELECTOR = "kubectl patch svc webapp-svc -p '{\"spec\":{\"selector\":{\"app\":\"webapp\"}}}'"
FIXES = {
    # 고정 미션 chaos_type
    "pod_failure": [FIX_IMAGE],
    "memory_stress": ["kubectl set resources deployment/nginx --limits=memory=128Mi"],
    "service_misconfig": [FIX_SELECTOR],
    "network_latency": [_remove(C0 + "/readinessProbe")],
    "docker_container_stopped": ["docker start training-app"],
    "docker_network_disconnect": ["docker network connect training-net training-app"],
    "docker_cpu_throttle": ["docker update --cpus 1 training-app"],
    "linux_disk_pressure": ["rm /tmp/afterfail/afterfail-fill.dat"],
    "linux_cpu_saturation": ["pkill -f afterfail-cpuburn"],
    "linux_process_flood": ["pkill -f afterfail-worker"],
    # AI fault_type
    "image_pull_error": [FIX_IMAGE],
    "crash_loop": [_remove(C0 + "/command")],
    "oom_killed": ["kubectl set resources deployment/nginx --limits=memory=128Mi"],
    "service_selector_mismatch": [FIX_SELECTOR],
    "probe_failure": [_remove(C0 + "/readinessProbe")],
    "configmap_misconfig": [_remove(C0 + "/volumeMounts", "/spec/template/spec/volumes")],
    "liveness_probe_failure": [_remove(C0 + "/livenessProbe")],
    "init_container_failure": [_remove("/spec/template/spec/initContainers")],
    "node_selector_mismatch": [_remove("/spec/template/spec/nodeSelector")],
    "compound_probe_cascade": [FIX_IMAGE, _remove(C0 + "/readinessProbe")],
    "compound_crash_service": [_remove(C0 + "/command"), FIX_SELECTOR],
    "wrong_image_registry": [FIX_IMAGE],
    "secret_ref_missing": ["kubectl create secret generic missing-app-secret --from-literal=key=value"],
    "pvc_unbound": [_remove(C0 + "/volumeMounts", "/spec/template/spec/volumes"), "kubectl delete pvc nginx-data"],
    "cpu_throttle": ["kubectl set resources deployment/nginx --limits=cpu=100m --requests=cpu=50m"],
}

RESULTS = []


def log(*a):
    print(*a, flush=True)


def psql(sql):
    return subprocess.run(
        ["docker", "compose", "exec", "-T", "postgres", "psql", "-U", "postgres", "-d", "k8s_survival", "-tAc", sql],
        capture_output=True, text=True, cwd=REPO,
    ).stdout.strip()


class Terminal:
    def __init__(self, session_id, token):
        self.url = f"{WS}/ws/terminal/{session_id}?token={token}"

    async def __aenter__(self):
        self.ws = await websockets.connect(self.url, max_size=2**22)
        first = json.loads(await asyncio.wait_for(self.ws.recv(), 60))
        assert "Connected to namespace" in json.dumps(first, ensure_ascii=False), first
        return self

    async def __aexit__(self, *exc):
        await self.ws.close()

    async def run(self, command, confirmed=False):
        await self.ws.send(json.dumps({"type": "command", "command": command, "confirmed": confirmed}))
        while True:
            msg = json.loads(await asyncio.wait_for(self.ws.recv(), 60))
            if msg.get("type") == "confirm":
                return await self.run(command, confirmed=True)
            if msg.get("type") in ("output", "error"):
                return msg


async def poll(fn, want, timeout=180, every=3):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = await fn()
        if want(last):
            return True, last
        await asyncio.sleep(every)
    return False, last


async def main():
    async with httpx.AsyncClient(base_url=BASE, timeout=180) as c:
        user = "e2e" + uuid.uuid4().hex[:8]
        r = await c.post("/api/auth/register", json={"username": user, "password": "E2e-pass-1234"})
        assert r.status_code == 201, r.text
        r = await c.post("/api/auth/login", data={"username": user, "password": "E2e-pass-1234"})
        token = r.json()["access_token"]
        c.headers["Authorization"] = f"Bearer {token}"
        log("user", user)

        envs = [e["id"] for e in (await c.get("/api/environments")).json()["items"] if e["status"] == "available"]
        log("available environments:", envs)

        for env in envs:
            r = await c.post("/api/terminal/sessions", json={"environment": env})
            assert r.status_code == 201, r.text
            session = r.json()
            async with Terminal(session["id"], token) as term:
                # ---- 고정 미션: 잠금 순서대로 ----
                missions = sorted((await c.get("/api/missions/", params={"environment": env})).json(), key=lambda m: m["level"])
                for m in missions:
                    row = {"kind": "static", "environment": env, "level": m["level"], "chaos_type": m["chaos_type"]}
                    t0 = time.monotonic()
                    r = await c.post("/api/missions/start", json={"mission_id": m["id"]})
                    if r.status_code != 201:
                        row.update(ok=False, error="start " + r.text); RESULTS.append(row); log(row); continue
                    pre = (await c.post("/api/missions/check")).json()
                    row["pre_check_status"] = pre["attempt"]["status"]
                    if m["level"] == 1 and env == "kubernetes":
                        ch = await c.post("/api/chat/", json={"message": "지금 무엇부터 봐야 하나요?", "hint_level": 1})
                        row["tutor"] = {"status": ch.status_code, "fallback": ch.json().get("fallback_used"), "len": len(ch.json().get("response", ""))}
                    outs = [await term.run(cmd) for cmd in FIXES[m["chaos_type"]]]
                    row["fix_outputs"] = [o.get("type") + ":" + str(o.get("exit_code", "")) for o in outs]
                    ok, last = await poll(lambda: c.post("/api/missions/check"), lambda r: r.json()["attempt"]["status"] == "completed")
                    row.update(ok=ok and pre["attempt"]["status"] != "completed", score=last.json()["attempt"].get("final_score"),
                               seconds=round(time.monotonic() - t0, 1))
                    if not ok:
                        await c.post("/api/missions/abandon")
                        row["last"] = last.json()
                    RESULTS.append(row); log(row)

                # ---- AI 시나리오: 실제 LLM, 4난이도 ----
                for difficulty in ("beginner", "intermediate", "advanced", "expert"):
                    row = {"kind": "ai", "environment": env, "difficulty": difficulty}
                    t0 = time.monotonic()
                    r = await c.post("/api/scenarios/start-random", json={"difficulty": difficulty, "environment": env, "randomize": True})
                    if r.status_code != 200:
                        row.update(ok=False, error=f"start {r.status_code} {r.text[:300]}"); RESULTS.append(row); log(row); continue
                    sc = r.json()
                    row["title"] = sc["title"]
                    row["generate_s"] = round(time.monotonic() - t0, 1)
                    row["fault_type"] = fault = psql(f"select fault_type from generated_scenarios where id='{sc['scenario_id']}'")
                    row["rules"] = psql(f"select string_agg(rule_type||':'||guard_status||':'||query, ' | ') from validation_rules where scenario_id='{sc['scenario_id']}'")[:300]
                    pre = (await c.post("/api/scenarios/current/check")).json()
                    row["pre_resolved"] = pre["resolved"]
                    ch = await c.post("/api/chat/", json={"message": "무엇이 문제인지 단서를 주세요", "hint_level": 2})
                    row["tutor"] = {"status": ch.status_code, "fallback": ch.json().get("fallback_used"), "len": len(ch.json().get("response", ""))}
                    if fault not in FIXES:
                        row.update(ok=False, error="no fix for " + fault)
                        await c.post("/api/scenarios/current/abandon"); RESULTS.append(row); log(row); continue
                    outs = [await term.run(cmd) for cmd in FIXES[fault]]
                    row["fix_outputs"] = [o.get("type") + ":" + str(o.get("exit_code", "")) for o in outs]
                    ok, last = await poll(lambda: c.post("/api/scenarios/current/check"), lambda r: r.json()["resolved"])
                    row.update(ok=ok and not pre["resolved"], score=last.json().get("score"), seconds=round(time.monotonic() - t0, 1))
                    if not ok:
                        row["last"] = last.json()
                        await c.post("/api/scenarios/current/abandon")
                    RESULTS.append(row); log(row)

    passed = sum(1 for r in RESULTS if r.get("ok"))
    log(f"\nSUMMARY {passed}/{len(RESULTS)} passed")
    json.dump(RESULTS, open(sys.argv[1], "w"), ensure_ascii=False, indent=2)


asyncio.run(main())
