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
| `--disable traefik` | k3s 기본 Ingress가 호스트 80/443을 잡아 Caddy와 충돌한다 |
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
docker compose -f docker-compose.yml -f infra/deploy/docker-compose.prod.yml up -d --build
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

모든 포트는 `127.0.0.1`에만 열린다. 호스트에서 frontend(`FRONTEND_PORT`, 기본 `3080`)만 공개한다.
배포 override는 frontend 포트를 3000에서 옮기고 backend(8000)·Postgres(5432)·Qdrant(6333/6334)의
호스트 포트는 열지 않는다. 모두 compose 내부 네트워크로만 통신한다. 그래서 호스트에 이미 같은 포트를
쓰는 서비스가 있어도 충돌하지 않는다. 상태 확인은 `curl localhost:3080/health`(frontend 경유)로 한다. `!override`·`!reset` 문법을 쓰므로
Docker Compose v2.24.4 이상이 필요하다(`docker compose version`).
`/api`, `/ws`는 frontend 컨테이너의 nginx가 backend로 넘긴다.

Caddy 예시(`/etc/caddy/Caddyfile`, 인증서 자동 발급·WebSocket 처리 포함):

```
afterfail.nangman.cloud {
    reverse_proxy 127.0.0.1:3080
}
```

DNS A 레코드가 서버를 가리키고 80/443이 열려 있어야 인증서가 발급된다.

## 주의

- `POSTGRES_PASSWORD`는 볼륨이 **처음 생성될 때만** 적용된다. 이미 기본 compose로 띄운
  볼륨(`postgres` 비밀번호)이 있으면 `ALTER USER postgres PASSWORD '...'`로 바꾸거나 볼륨을 새로 만든다.
- 모니터링 profile(Grafana)은 공개 경로를 따로 설계하지 않았다. 쓰려면 SSH 터널로 접근한다.
