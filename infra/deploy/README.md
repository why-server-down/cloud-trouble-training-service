# 개인 서버 배포 (Ubuntu + Docker Compose)

기본 `docker-compose.yml`은 로컬 개발용이다. 배포에서는 `docker-compose.prod.yml`을 겹쳐 쓴다.

## 1. 서버 준비

```bash
git clone <repo> && cd cloud-trouble-training-service
cp infra/deploy/.env.prod.example .env
chmod 600 .env
# SECRET_KEY, POSTGRES_PASSWORD, GEMINI_API_KEY 등을 채운다
openssl rand -hex 32   # SECRET_KEY
openssl rand -hex 24   # POSTGRES_PASSWORD
```

kubeconfig가 필요한 구성이면 `.runtime/kubeconfig`도 같은 방식(scp + `chmod 600`)으로 따로 둔다.

## 2. 기동

```bash
docker compose -f docker-compose.yml -f infra/deploy/docker-compose.prod.yml up -d --build
```

- 필수 값이 비어 있으면 compose가 기동 전에 실패하며 어떤 키인지 알려 준다.
- backend는 기동할 때마다 `alembic upgrade head`를 먼저 실행한다.
- `VITE_*`를 바꾸면 frontend 이미지를 다시 빌드해야 반영된다(`--build`).

## 3. 리버스 프록시 + TLS

모든 포트는 `127.0.0.1`에만 열린다. 호스트에서 frontend(`:3000`)만 공개한다.
`/api`, `/ws`는 frontend 컨테이너의 nginx가 backend로 넘긴다.

Caddy 예시(`/etc/caddy/Caddyfile`, 인증서 자동 발급·WebSocket 처리 포함):

```
afterfail.nangman.cloud {
    reverse_proxy 127.0.0.1:3000
}
```

DNS A 레코드가 서버를 가리키고 80/443이 열려 있어야 인증서가 발급된다.

## 주의

- `POSTGRES_PASSWORD`는 볼륨이 **처음 생성될 때만** 적용된다. 이미 기본 compose로 띄운
  볼륨(`postgres` 비밀번호)이 있으면 `ALTER USER postgres PASSWORD '...'`로 바꾸거나 볼륨을 새로 만든다.
- 모니터링 profile(Grafana)은 공개 경로를 따로 설계하지 않았다. 쓰려면 SSH 터널로 접근한다.
