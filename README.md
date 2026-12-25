# FitBoost-Site

FitBoost 앱 소개 사이트입니다. GitHub Pages가 `docs/`를 그대로 내보냅니다.
https://bbdyno.github.io/FitBoost-Site/

## 고치는 법

`docs/`의 HTML은 손으로 고치지 않고 `src/`에서 만듭니다.

- `src/i18n/<언어>.json` 소개 페이지 문구 (ko, en, ja, zh-hans, zh-hant)
- `src/templates/index.html` 소개 페이지 틀
- `src/templates/doc.html` 개인정보·약관·지원 페이지 틀
- `src/pages/<언어>/` 개인정보·약관·지원 본문과 제목
- `docs/assets/site.css`, `docs/assets/site.js` 스타일과 움직임 (직접 고침)

고친 뒤 다시 만듭니다.

```
python3 tools/build.py
```

한국어는 `docs/` 바로 아래, 나머지 언어는 `docs/<언어>/` 아래에 생깁니다.
스토어와 구글 동의 화면이 `privacy.html`, `terms.html`, `support.html` 한국어
주소를 걸고 있으니 한국어 자리는 옮기지 않습니다. `docs/go.html`(공유 링크)과
`docs/course.html`(앱이 보내는 코스 링크)은 빌드와 상관없는 손으로 쓴 파일입니다.
코스 링크는 앱이 한 주소로만 만들므로 `course.html` 한 장이 다섯 언어 문구를 품고,
사이트 첫 화면과 같은 규칙(저장한 언어, 그다음 브라우저 언어)으로 고릅니다. 코스는 주소의
`#` 뒤에만 실리고 이 페이지는 그것을 어디에도 보내지 않으니, 분석·광고 스크립트를 넣지 않습니다.

공유 미리보기 그림 `docs/assets/og.png`는 `src/og.html`을 크롬으로 찍어 만듭니다.
명령은 그 파일 머리에 있습니다.

## 사용 가이드

`docs/guide/`(언어별 `docs/<언어>/guide/`)의 사용 가이드와 물어보기 검색도 같은
빌드로 만듭니다. 쓰는 규칙은 `tools/guide.py` 머리에 있습니다.

- `src/guide/<언어>/meta.json` 주제 순서·제목·설명과 첫 화면의 자주 찾는 것
- `src/guide/<언어>/<주제>.html` 주제 본문. 섹션 하나가 검색 항목 하나입니다.
- `src/guide/<언어>/queries.json` 검색 시험. 질의마다 기대한 섹션이 1위여야 합니다.
- `src/templates/guide.html` 가이드 틀, `docs/assets/guide.js` 검색과 물어보기 (직접 고침)

메뉴·버튼 이름은 `{{> tabMenu > setAppSettings}}`처럼 앱 문구 키로 적고, 빌드가 옆 폴더의
앱 저장소(`../FitBoost/lib/l10n/`) 문구로 바꿔 넣습니다. 앱 저장소가 다른 곳에 있으면
`FITBOOST_APP=경로`로 알려 줍니다. 앱에서 메뉴 이름을 바꿨으면 이 빌드를 다시 돌려
가이드에도 반영합니다. 키가 없어졌거나, 언어끼리 주제·섹션 구성이 다르거나, 다른 언어
본문에 한국어가 남았거나, 검색 시험이 어긋나면 빌드가 멈춥니다. 검색 시험에는 `node`가
필요합니다.

## 러닝화 목록

앱의 러닝화 목록 원본은 `docs/shoes/catalog.json` 한 파일입니다. 앱은 러닝화 화면을 열 때
이 파일이 바뀌었는지 묻고 바뀌었으면 받아서 바로 보여 줍니다. 여기에 모델을 더해 게시하면
앱을 새로 내지 않아도 됩니다. 깃허브 페이지가 파일을 10분쯤 붙들고 있어 그만큼 늦을 수 있습니다.

더하는 길은 셋입니다.

1. 깃허브에서 Actions → 러닝화 추가 → Run workflow를 누르고 칸을 채웁니다. 휴대폰에서도 됩니다.
   목록에 더하고 게시까지 합니다.
2. `docs/shoes/catalog.json`을 열어 한 줄 더합니다. 한 줄이 한 모델이고 자리는 상관없습니다.
   앱이 출시 시점 최신순으로 놓습니다.
3. 내려받은 저장소에서 `python3 tools/shoes.py add --brand Nike --model "Pegasus 43" ...`

지키는 것:

- `brand`·`model`은 다섯 언어 화면에 그대로 나오므로 한글을 쓰지 않습니다. 한글 이름은 검색용
  `korean`에 적습니다.
- `stackMm`(뒤꿈치 밑창 두께), `plate`, `releasedOn`은 확인한 값만 적고 모르면 뺍니다.
  근거 주소는 `source`에 적습니다. 출시 시점은 모르고 이미 팔고 있던 때만 알면 `seenOn`에 적습니다.
  차례를 정하는 데만 쓰고 화면에는 나오지 않습니다.
- 이미 쓰는 `id`는 바꾸지 않습니다. 사용자 러닝화에 저장돼 있습니다. 꼭 바꿔야 하면
  `aliases`에 `"옛 id": "새 id"`를 적습니다.

푸시하면 잘못 적은 것이 있는지 자동으로 검사합니다(`python3 tools/shoes.py check`). 앱은 잘못
적은 항목만 건너뛰고, 목록이 절반 아래로 줄면 받지 않습니다. 앱을 낼 때는
`python3 tools/shoes.py export`로 앱에 넣는 사본을 새로 씁니다.

## 대회장 목록 (HYROX)

앱의 HYROX 대회장 공식 도면·회차·`IN Arch` 진입 규칙 원본은 `docs/venues/hyrox-catalog.json`(Schema v2)입니다.
앱은 시작할 때와 아레나 시뮬레이터·대회 탭을 열 때 `ETag`(`If-None-Match`) 조건부 요청으로 변경 여부를 확인하고,
`revision`이 올라가 있으면 앱 업데이트 없이 로컬 디스크 캐시와 화면을 즉시 갱신합니다.

- 주최 측 공식 코스 맵이 확인된 경기장만 `officialMeasured`(2D/3D 도면 포함)로 싣고, 공식 맵 공개 전인 경기장은 가상 도면(`hallStandard`) 없이 `pendingOfficialMap`(홀·일정·직전 회차 참고 진입 횟수만 포함)으로 싣습니다.
- 새 공식 맵이 발표되면 앱 저장소에서 `python3 tooling/hyrox_courses/build.py`를 실행해 `revision`을 올리고 이 파일을 갱신해 푸시합니다.
- 푸시·PR 시 GitHub Actions(`python3 tools/venues.py check`)가 Schema v2 무결성, 트랙 둘레-`lapMeters` 정합성, 8개 스테이션 순서, 비한국어 한글 혼입 0건, 별칭·폐기 ID 충돌 여부를 자동 검사합니다.
