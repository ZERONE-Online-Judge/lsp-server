# ZOJ LSP Server

ZOJ Contest와 ZOJ Problems 코드 편집기의 자동 완성, 오류 진단, 정의 이동과
타입 정보를 제공하는 전용 LSP 서버입니다. 플랫폼 API는 접근 권한을 확인해
짧은 연결 티켓만 발급하고, 코드 분석은 별도 VM의 격리 컨테이너에서 처리합니다.

공통 카탈로그의 22개 제출 옵션을 지원합니다. C/C++·Python/PyPy·Java 8/17/21/25·
Kotlin 1.9/2.4·JavaScript·TypeScript·C#·Go·Rust를 각 제출 SDK에 연결합니다.
이미지·기능·격리 검증을 마친 프로필만 별도 manifest로 활성화합니다.
분석 연결이 없어도 코드 편집과 제출은 계속됩니다.

## 구성

| 경로 | 내용 |
| --- | --- |
| `zoj_lsp/` | WebSocket 게이트웨이, 프로필, 세션 제한, 재연결·정리 |
| `lsp_runtimes/` | 8개 분석 엔진의 이미지 빌드와 검증 도구 |
| `zoj_lsp_auth/` | 콘테스트·문제집과 공유하는 연결 티켓 계약 |
| `zoj_judge_formats/` | 공통 제출 언어 카탈로그 스냅샷 |
| `packages/lsp-auth/` | 같은 인증 계약 wheel을 재현하는 빌더 |
| `deploy/lsp/` | 환경 설정 예시, 비활성 프로필 목록, 프록시 설정 |
| `compose.lsp.yml` | LSP 전용 스택 |
| `tests/` | 인증, 프로토콜, 제한, 정리와 이미지 도구 회귀 검사 |

서버 코드는 `core-services-v1`에서 분리했습니다. 공통 티켓 계약과 언어 카탈로그의
원본 커밋·파일 해시는 `SHARED-SOURCES.json`에 기록합니다. 공통 계약을 바꿀 때는
양쪽 발급자에 배포할 wheel과 카탈로그 버전을 함께 갱신합니다.

## 로컬 검사

Python 3.11 이상을 사용합니다. 실제 이미지 빌드는 고정된 Docker 기반 환경을
사용하며, 테스트 통과만으로 운영 환경의 격리가 검증되는 것은 아닙니다.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python tools/check_shared_sources.py
.venv/bin/python -m pytest -q
```

## 서버 준비

Ubuntu Server 24.04 LTS를 설치한 전용 VM에서 운영합니다. Docker Engine,
Compose 플러그인, Buildx, cgroup v2·systemd와 gVisor/runsc가 필요합니다.
현재 전용 VM은 10 vCPU·12GiB이며 분석 세션의 메모리 예약 합계는 8GiB로 제한합니다. 실제 동시 접속 한도는
해당 서버에서 부하·격리·정리 검증을 마친 뒤 설정합니다.

새 Ubuntu VM에서는 검증된 runsc 바이너리와 필수 보조 파일 5개를 함께 준비한 뒤 다음 초기 설치
도구를 사용할 수 있습니다. 이 도구는 기존 Docker 설정을 덮어쓰지 않습니다.
`--enable-deploy-sudo`는 이 전용 VM에서 배포 계정의 루트 배포·검증 실행을
허용하는 명시적인 선택입니다. 설치 스크립트 내용을 확인한 뒤 사용합니다.

```sh
sudo bash tools/bootstrap_ubuntu.sh /path/to/verified/runsc zoj-lsp
```

기본 보조 파일 위치는 `/path/to/verified/gvisor-bin/`이며 다른 위치는
`RUNSC_COMPANION_DIR`로 지정합니다. `tools/runsc-files.json`에 고정된
`gvisor_sentry`, `checkpointgofer`, `runsc-metric-server`,
`gvisor-sentry-prewarmer`, `runsc-fd-parking`이 모두 필요합니다. 초기 설치는
패키지 변경 전에 전체 해시를 검사하고 Root 전용 staging에서 다시 검증한
뒤 기존 파일을 덮지 않고 게시합니다. `runsc --version`만 성공한 상태는
완전한 런타임 설치로 인정하지 않습니다.

설치와 접근 권한 설정을 끝낸 후 다음 읽기 전용 검사를 실행합니다.

```sh
python3 tools/preflight.py
```

이 검사는 Compose 누락 등 배포 전제 조건을 확인합니다. 컨테이너·네트워크·볼륨을
만들지 않으며, 실행 환경의 기능·격리 검증을 대신하지 않습니다.

## 빌드와 활성화

1. 검증된 제출 도구체인 이미지를 전용 Docker 엔진에 준비합니다.
2. [분석 엔진 빌드 안내](lsp_runtimes/README.md)에 따라 사용할 분석 엔진 이미지를 만듭니다.
3. `deploy/lsp/gateway.env.example`을 보호된 운영 환경 파일로 복사하고,
   두 플랫폼에 서로 다른 서명 키와 정확한 Origin을 설정합니다.
4. [운영 안내](deploy/lsp/README.md)에 따라 이미지·프로필과 실제 새 서버의
   메모리·CPU·프로세스 제한, 네트워크 격리, 연결 종료 후 정리를 검증합니다.
5. 검증 보고서에 묶인 별도 manifest로만 프로필을 활성화하고,
   실제 로그인·티켓·공개 WebSocket 연동을 확인한 뒤 플랫폼 기능을 켭니다.

저장소의 `profiles.disabled.json`은 모든 프로필이 비활성인 기본값입니다.
운영 키, 쿠키, 검증 자료와 사용자 코드는 저장소에 넣지 않습니다.
게이트웨이 상태 볼륨에는 인스턴스 식별자·잠금·티켓 재사용 방지 기록만 저장합니다.

분석 컨테이너는 네트워크 없는 runsc 환경, 읽기 전용 루트, 제한된 tmpfs와
CPU·메모리·PID 제한으로 실행됩니다. Docker 소켓은 이 전용 VM의 게이트웨이만
사용하며 SSO·플랫폼 API·채점기 스택과 공유하지 않습니다.

GitHub 워크플로는 정적·회귀 검사만 수행합니다. 저장소 push로 운영 서버가
자동 배포되거나 분석 기능이 활성화되지 않습니다.
