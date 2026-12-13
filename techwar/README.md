# 기술 전쟁사 (16:9 롱폼)

AI·반도체 기술 경쟁의 뒷이야기를 8~10분 영상으로 만드는 시리즈입니다.
에피소드마다 `epNN-<slug>.yml` 하나가 대본, 장면 설계, 출처, 발음 사전을 모두 담습니다.

## 렌더

```bash
SHORTS_CHROMIUM=/opt/pw-browsers/chromium python -m pipeline.render_longform techwar/ep01-transformer.yml
# 미리보기만 (영상 없이 장면 시트 + 썸네일): --sheet-only
```

결과물
- `build/<stem>/<stem>.mp4`: 영상 (커밋하지 않음)
- `build/<stem>/script.md`: 실제 타이밍이 들어간 대본표 (검수용)
- `build/<stem>/youtube.txt`: 제목, 설명, 실제 시간이 들어간 챕터, 태그
- `techwar/previews/<stem>-thumb.jpg`, `-sheet.jpg`: 썸네일, 장면 시트

설정은 `pipeline/config.yml`의 `longform:` 블록(음성, 속도, 장면 사이 쉼, 자막 폭, 배경음)에 있습니다.

## 대본 쓰는 법

- `narration`: 읽을 문장. 자막에는 적힌 그대로(ChatGPT), 음성에는 `pronunciation` 읽기(챗지피티)로 나갑니다.
- `source`: 화면 왼쪽 아래 출처 표기. 숫자나 인용이 나오는 장면에는 꼭 넣습니다.
- `visual.type`: title, counter, acronym, paper, translate, seq, attention, hbars, vbars, icons,
  timeline, path, news, donut, versus, scale, alert, chat, drop, merge, people, quote, cta
- `cue: "단어"`: 그 단어를 말하는 순간에 애니메이션이 나오게 합니다. 항목별로 `tag_cue`, `mark_cue`처럼 이름을 붙일 수도 있습니다.

## 시즌 1 계획

1. 트랜스포머: 구글이 만든 무기, 오픈AI가 먼저 쐈다 (EP.01)
2. 딥마인드 vs 오픈AI: 같은 꿈, 다른 길
3. 애플은 왜 인텔을 버렸나 (ARM 전환)
4. 이미지 생성 AI 전쟁: 스테이블 디퓨전이 문을 열었다
5. CUDA: 엔비디아가 10년 동안 판 해자
6. AlexNet: GPU 두 장이 바꾼 AI
7. TPU: 구글은 왜 칩을 직접 만들었나
8. 음성 비서 전쟁: 시리, 알렉사, 그리고 몰락

## 업로드 전 체크

- 업로드와 공개는 하지 않습니다. 사람이 검수한 다음에만 합니다.
- 검증 표시가 없는 2차 출처 숫자는 업로드 전에 원문으로 다시 확인합니다.
- 설명란에 AI 음성·AI 보조 작성 사실을 밝힙니다 (`youtube.txt`에 자동 포함).
