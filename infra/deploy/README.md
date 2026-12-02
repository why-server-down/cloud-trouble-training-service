# 개인 서버 배포 (Ubuntu + Docker Compose)

기본 `docker-compose.yml`은 로컬 개발용이다. 배포에서는 `docker-compose.prod.yml`을 겹쳐 쓴다.

## 1. Kubernetes 클러스터 (k3s)

훈련 터미널의 명령은 클러스터 안의 샌드박스 Pod에서 실행된다(`TERMINAL_BACKEND=sandbox`).
클러스터가 없으면 웹은 떠도 미션을 시작할 수 없다. 서버 한 대라면 k3s가 가장 가볍다.
k3s는 자체 containerd를 쓰므로 Docker와 함께 설치해도 된다. 메모리는 k3s와 앱을 합쳐 4GB 이상을 권장한다.

### 1-1. 설치

```bash
curl -sfL https://get.k3s.io | INSTALL_K3S_CHANNEL=v1.34 sh -s - server \
  --disable traefik \
  --disable servicelb \
  --tls-san host.docker.internal
```

옵션마다 이유가 있다. 빼지 않는다.

| 옵션 | 이유 |
|---|---|
| `INSTALL_K3S_CHANNEL=v1.34` | 기본(stable) 채널은 훨씬 새 버전이다. 샌드박스 toolbox 이미지(`alpine/k8s:1.34.1`)와 kubectl 마이너 버전을 맞춘다 |
| `--disable traefik` | k3s 기본 Ingress가 호스트 80/443을 잡아 호스트 nginx와 충돌한다 |
| `--disable servicelb` | LoadBalancer 서비스가 호스트 포트를 잡지 않게 한다 |
| `--tls-san host.docker.internal` | backend 컨테이너가 이 이름으로 API 서버에 접속한다. 인증서에 없으면 TLS 검증이 실패한다 |

사용자 계정에서 kubectl·helm을 쓰도록 kubeconfig를 복사한다.

```bash
mkdir -p ~/.kube
sudo cp /etc/rancher/k3s/k3s.yaml ~/.kube/config
sudo chown "$USER" ~/.kube/config && chmod 600 ~/.kube/config
echo 'export KUBECONFIG=~/.kube/config' >> ~/.bashrc && export KUBECONFIG=~/.kube/config
kubectl get nodes   # Ready 확인
```

### 1-2. backend용 kubeconfig

backend 컨테이너는 `.runtime/kubeconfig`를 읽는다. k3s kubeconfig의 `127.0.0.1`은 컨테이너 자신을
가리키므로 호스트 주소로 바꾼다. **compose를 띄우기 전에 파일이 있어야 한다.** 없으면 Docker가
그 경로에 빈 디렉터리를 만든다. 저장소를 clone한 디렉터리에서 실행한다.

```bash
cd ~/cloud-trouble-training-service   # git clone 한 위치
mkdir -p .runtime
sudo sed 's#https://127.0.0.1:6443#https://host.docker.internal:6443#' \
  /etc/rancher/k3s/k3s.yaml > .runtime/kubeconfig
chmod 600 .runtime/kubeconfig
```

이 kubeconfig는 클러스터 관리자 권한이다. backend가 뚫리면 클러스터 전체가 넘어간다.
`infra/k8s/base/rbac.yaml`에 최소 권한 ServiceAccount(`afterfail-backend`)가 있으니
운영이 안정되면 그 토큰으로 만든 kubeconfig로 바꾼다.

### 1-3. 방화벽

API 서버(6443)는 외부에 열지 않는다. 대신 Docker 브리지에서 오는 접속은 허용해야 한다.
ufw 기본 정책이 incoming deny이면 backend 컨테이너가 호스트 6443에 닿지 못한다.

```bash
sudo ufw allow from 172.16.0.0/12 to any port 6443 proto tcp
# compose 네트워크 대역 확인: docker network inspect cloud-trouble-training-service_default -f '{{(index .IPAM.Config 0).Subnet}}'
```

### 1-4. Chaos Mesh (실제 장애 주입)

`CHAOS_BACKEND=mock`이면 장애가 실제로 주입되지 않는다. 실제 주입을 쓰려면 설치한다.
k3s는 containerd 소켓 경로가 일반 경로와 다르다(Chaos Mesh 공식 문서의 K3s 항목).

```bash
curl -fsSL https://raw.githubusercontent.com/helm/helm/main/scripts/get-helm-3 | bash
helm repo add chaos-mesh https://charts.chaos-mesh.org
helm install chaos-mesh chaos-mesh/chaos-mesh -n chaos-mesh --create-namespace \
  --set chaosDaemon.runtime=containerd \
  --set chaosDaemon.socketPath=/run/k3s/containerd/containerd.sock
kubectl -n chaos-mesh get pods   # 전부 Running 확인
```

설치 후 `.env`에서 `CHAOS_BACKEND=chaos_mesh`로 바꾼다. 네임스페이스를 `chaos-mesh`가 아닌
곳에 설치했다면 `.env`에 `CHAOS_MESH_NAMESPACE`도 지정한다.

### 1-5. 샌드박스 이미지 미리 받기

k3s는 Docker와 이미지 저장소가 따로라서, 처음 쓰는 이미지를 세션을 열 때 받는다. 실측으로
`alpine/k8s:1.34.1`(343MB)은 약 54초, `nginx:1.29`(63MB)는 약 46초가 걸렸고, 그동안 첫 사용자는
터미널이 뜨기를 기다린다. 한 번 받으면 재사용하므로 배포 직후 미리 받아 둔다.

```bash
sudo k3s crictl pull docker.io/alpine/k8s:1.34.1        # Kubernetes 환경 터미널(toolbox)
sudo k3s crictl pull docker.io/nicolaka/netshoot:v0.13  # Linux 환경 터미널
sudo k3s crictl pull docker.io/library/nginx:1.29       # Kubernetes 미션 대상 워크로드
```

이미지 이름은 backend 설정 기본값이다. `.env`에서 `SANDBOX_*_IMAGE`·`TRAINING_K8S_IMAGE`를 바꿨다면
그 값으로 받는다. 세션이 느릴 때는 `kubectl get events -A --sort-by=.lastTimestamp | grep -i pull`로
이미지 받는 시간이 원인인지 확인한다.

## 2. 서버 준비

```bash
git clone <repo> && cd cloud-trouble-training-service
cp infra/deploy/.env.prod.example .env
chmod 600 .env
# SECRET_KEY, POSTGRES_PASSWORD, GEMINI_API_KEY 등을 채운다
openssl rand -hex 32   # SECRET_KEY
openssl rand -hex 24   # POSTGRES_PASSWORD
```

## 3. 기동

```bash
# 관측 대시보드(Grafana)까지 쓰려면 --profile monitoring 을 붙인다(5절)
docker compose -f docker-compose.yml -f infra/deploy/docker-compose.prod.yml --profile monitoring up -d --build
```

- 필수 값이 비어 있으면 compose가 기동 전에 실패하며 어떤 키인지 알려 준다.
- backend는 기동할 때마다 `alembic upgrade head`를 먼저 실행한다.
- `VITE_*`를 바꾸면 frontend 이미지를 다시 빌드해야 반영된다(`--build`).

기동 후 backend가 클러스터에 닿는지 확인한다.

```bash
docker compose -f docker-compose.yml -f infra/deploy/docker-compose.prod.yml logs backend | tail -30
docker compose -f docker-compose.yml -f infra/deploy/docker-compose.prod.yml exec backend kubectl get nodes
```

backend 이미지의 kubectl은 v1.30이라 클러스터(v1.34)와 버전 차이 경고가 나올 수 있다. 여기서는 연결 확인 용도로만 쓴다.

## 4. 리버스 프록시 + TLS

### 열리는 포트

호스트에 열리는 것은 frontend 하나뿐이다(`127.0.0.1:${FRONTEND_PORT}`, 기본 `3080`).
backend(8000)·Postgres(5432)·Qdrant(6333/6334)는 호스트 포트를 열지 않고 compose 내부 네트워크로만
통신한다. 그래서 호스트에 이미 같은 포트를 쓰는 서비스가 있어도 충돌하지 않는다.
`/api`, `/ws`는 frontend 컨테이너의 nginx가 backend로 넘기고, 상태 확인은 `curl localhost:3080/health`로 한다.
`!override`·`!reset` 문법을 쓰므로 Docker Compose v2.24.4 이상이 필요하다(`docker compose version`).

### 바인드 주소: 리버스 프록시 위치에 맞춘다

| 리버스 프록시 위치 | 설정 |
|---|---|
| 같은 서버에 직접 설치한 nginx (apt) | 기본값 그대로. `127.0.0.1:3080`에 닿는다 |
| **다른 서버의 nginx** (현재 운영 구조) | `.env`에 `FRONTEND_BIND=<이 서버의 사설 IP>`. 아래 "다른 서버의 nginx" 참고 |
| 같은 서버의 Docker 컨테이너 nginx | 컨테이너 안의 `127.0.0.1`은 호스트가 아니다. 그 nginx 컨테이너를 이 compose 네트워크에 붙이고 `frontend:80`으로 넘기는 것이 가장 안전하다 |

`FRONTEND_BIND=0.0.0.0`은 권하지 않는다. **Docker가 게시한 포트는 iptables에서 ufw보다 먼저
처리되므로 ufw로 막아도 3080이 모든 인터페이스에 그대로 열린다.** 공인 IP가 붙은 서버라면 TLS 없이
앱에 직접 접근할 수 있다.

### 다른 서버의 nginx

프록시가 다른 서버에 있으면 `127.0.0.1`에는 닿지 않는다. 이 상태에서는 앱이 정상이어도 프록시가 502를 낸다.
nginx 서버가 닿는 **이 서버의 사설 IP**에만 연다.

```bash
# 이 서버: nginx 서버와 같은 내부망 쪽 IP 확인 후 .env 에 지정
ip -4 -br addr
echo 'FRONTEND_BIND=192.168.0.20' >> .env            # 예시 IP
docker compose -f docker-compose.yml -f infra/deploy/docker-compose.prod.yml up -d frontend
docker compose -f docker-compose.yml -f infra/deploy/docker-compose.prod.yml ps frontend   # 192.168.0.20:3080->80

# nginx 서버: 연결 확인 → 아래 nginx 예시의 proxy_pass 를 http://192.168.0.20:3080 으로
curl -sS http://192.168.0.20:3080/health             # {"status":"ok"}
```

이렇게 열면 같은 내부망의 다른 기기도 3080에 닿는다(ufw로는 막히지 않는다). nginx 서버로만 좁히려면
Docker 전용 체인(`DOCKER-USER`)에 규칙을 넣는다. 재부팅하면 사라지므로 유지하려면 `iptables-persistent`
등으로 저장한다. 적용 후 nginx 서버에서는 닿고 다른 기기에서는 막히는지 확인한다.

```bash
sudo iptables -I DOCKER-USER -p tcp -m conntrack --ctorigdstport 3080 --ctdir ORIGINAL ! -s <NGINX_IP> -j DROP
```

### nginx 예시

`/etc/nginx/sites-available/afterfail` (WebSocket 업그레이드 헤더가 없으면 터미널이 연결되지 않는다).
다른 서버의 nginx라면 `proxy_pass`를 `http://<FRONTEND_BIND>:3080`으로 바꾼다. 기존 사이트 설정을
복사해 쓸 때도 WebSocket 헤더와 timeout 줄이 빠지지 않았는지 확인한다.

```nginx
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

server {
    listen 80;
    server_name afterfail.nangman.cloud;

    location / {
        proxy_pass http://127.0.0.1:3080;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        # 터미널 WebSocket 이 유휴 상태여도 끊지 않는다(기본 60초)
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }

    # ── 관측 대시보드 (5절, --profile monitoring 일 때) ──
    # Grafana 는 /grafana/ 하위 경로로 서비스하므로 경로를 자르지 않고 넘긴다(URI 없는 proxy_pass).
    location /grafana/ {
        proxy_pass http://127.0.0.1:3001;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;          # Grafana Live
        proxy_set_header Connection $connection_upgrade;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # 브라우저는 Prometheus 의 즉시 쿼리 API 만 쓴다. 그 한 경로의 GET 만 열고 나머지는 막는다.
    location = /prometheus/api/v1/query {
        limit_except GET { deny all; }
        proxy_pass http://127.0.0.1:9090/api/v1/query;
        proxy_set_header Host $host;
    }
    location /prometheus/ {
        return 404;
    }
}
```

다른 서버의 nginx라면 위 세 `proxy_pass`의 `127.0.0.1`을 모두 `FRONTEND_BIND` 값으로 바꾼다.

```bash
sudo ln -s /etc/nginx/sites-available/afterfail /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d afterfail.nangman.cloud   # TLS 발급 + 443 server 블록 자동 추가
```

`map` 블록은 `http` 컨텍스트에 한 번만 있어야 한다. 다른 사이트 설정에 이미 있으면 빼고 쓴다.
DNS A 레코드가 서버를 가리키고 80/443이 열려 있어야 인증서가 발급된다.

> 앱 안쪽 frontend 컨테이너의 nginx(`frontend/nginx.conf`)는 `/ws/`에 `proxy_read_timeout`이 없어
> 기본 60초다. 다만 backend(uvicorn 0.27 + websockets)가 20초마다 WebSocket ping을 보내므로
> (`ws_ping_interval` 기본 20초) 입력이 없어도 60초 timeout에 걸리지 않는다.

## 5. 관측 대시보드 (Grafana)

미션 화면의 관측 패널은 **브라우저가** Grafana를 iframe으로 띄우고 Prometheus에 준비 상태를 직접 쿼리한다.
그래서 둘 다 브라우저가 닿는 공개 주소가 있어야 하고, 같은 도메인의 하위 경로로 연다.

| 경로 | 대상 | 공개 범위 |
|---|---|---|
| `/grafana/` | Grafana (`GRAFANA_PORT`, 기본 3001) | 익명 Viewer. admin은 `GF_SECURITY_ADMIN_PASSWORD`로만 로그인 |
| `/prometheus/api/v1/query` | Prometheus (`PROMETHEUS_PORT`, 기본 9090) | 이 경로의 GET만. 나머지 Prometheus API·UI는 nginx가 404 |

`.env`에 아래를 넣고 frontend를 다시 빌드한다(빌드 시점에 박히는 값이다).

```env
VITE_GRAFANA_BASE_URL=https://afterfail.nangman.cloud/grafana
VITE_PROMETHEUS_BASE_URL=https://afterfail.nangman.cloud/prometheus
GF_SECURITY_ADMIN_PASSWORD=<openssl rand -hex 16>
```

```bash
docker compose -f docker-compose.yml -f infra/deploy/docker-compose.prod.yml --profile monitoring up -d --build
```

그다음 4절 nginx 예시의 `/grafana/`, `/prometheus/` location을 리버스 프록시에 추가한다.

배포 override가 바꾸는 것:

- Grafana: `/grafana/` 하위 경로로 서비스(`GF_SERVER_ROOT_URL`, `serve_from_sub_path`), secure 쿠키
- Prometheus: 배포용 `infra/deploy/monitoring/prometheus.yml`을 쓴다. 로컬 설정은 노드 이름을
  `desktop-control-plane`으로 하드코딩해 k3s에서 CPU·메모리·probe 지표가 비는데, 배포용은
  kube-api-proxy로 노드를 발견해 이름을 채운다. 쿼리 상한(`--query.timeout=10s`)도 둔다
- Grafana·Prometheus만 `FRONTEND_BIND`에 열고 Loki(3100)·Alertmanager(9093)는 닫는다

확인:

```bash
curl -s http://<FRONTEND_BIND>:3001/grafana/api/health                     # "database": "ok"
curl -s http://<FRONTEND_BIND>:9090/api/v1/targets | grep -o '"health":"[a-z]*"' | sort | uniq -c
# kubernetes-cadvisor / kubernetes-kubelet-probes / kube-state-metrics / backend 가 up 이어야 한다
```

- 모니터링 스택은 메모리를 추가로 쓴다(Prometheus·Grafana·Loki 등). 서버 여유를 확인한다.
- 익명 Viewer는 모든 사용자 네임스페이스의 지표를 볼 수 있다. 대시보드 URL을 아는 사람은 누구나 볼 수 있다는 뜻이다.

## 주의

- `POSTGRES_PASSWORD`는 볼륨이 **처음 생성될 때만** 적용된다. 이미 기본 compose로 띄운
  볼륨(`postgres` 비밀번호)이 있으면 `ALTER USER postgres PASSWORD '...'`로 바꾸거나 볼륨을 새로 만든다.
- 모니터링 profile 없이 띄우면 관측 패널이 비어 보인다. 대시보드가 필요 없으면 그대로 두어도 앱은 동작한다.
