# 9X9

Windows용 GPT·Claude 채팅 앱이다. 아홉 개 방마다 모델과 추론 강도를 선택하고, 한쪽 또는 양쪽 CLI에 메시지를 보낼 수 있다. GPT는 각 방의 `GPT` 폴더, Claude는 `CLD` 폴더에서 작업한다.

## 새 컴퓨터에서 실행

Windows x64에서 Tkinter가 포함된 Python, Node.js/npm, Claude Code를 설치한다. 프로젝트 루트의 PowerShell에서 앱이 사용하는 Codex CLI 버전을 설치한다.

```powershell
npm.cmd install --prefix .\.gpt-routing\runtime --no-save --package-lock=false --ignore-scripts --no-audit --no-fund @openai/codex@0.173.0
```

각 CLI의 정상 로그인 절차를 완료한 뒤 앱을 실행한다.

```powershell
.\.gpt-routing\runtime\node_modules\.bin\codex.cmd login
claude auth login
python -B .\chat_app.py
```

새 설치에서는 첫 전송 때 해당 컴퓨터의 CLI 세션을 만든다. 기존 Codex 데스크톱 채팅과 연결하려면 로컬 `.gpt-routing/desktop-threads.json`에 방 이름을 키로, 해당 컴퓨터의 데스크톱 채팅 ID를 값으로 지정한다. 앱 자체는 이 파일 없이도 사용할 수 있다.

## 로컬 데이터

대화 기록, 세션 ID, 방별 작업 파일, CLI 바이너리, Windows 바로가기는 Git에서 제외한다. 모델 제공자의 인증은 각 CLI가 관리한다.
