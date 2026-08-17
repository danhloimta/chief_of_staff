# ClassHub Engineering Chief of Staff

Repo này là nơi chạy root agent điều phối công việc kỹ thuật cho ClassHub. Anh
giao một yêu cầu ở mức nghiệp vụ; root agent đọc policy của ClassHub, phân loại
rủi ro, điều phối writer/reviewer qua Herdr, kiểm tra candidate và trả lại một
báo cáo ngắn.

## Phạm vi MVP

MVP hỗ trợ:

- chuẩn bị task contract và prompt có scope/authority rõ ràng;
- dùng ClassHub `bin/harness` làm durable record cho intake, story, decision và
  trace;
- writer làm việc trong Git worktree riêng qua Herdr;
- evidence và handoff gắn với đúng project/task/commit;
- Root khóa target branch/base trước khi giao việc; worker không được tự chọn;
- gate kiểm tra Git ancestry, file thực tế, `owns`, `does_not_own` và whitespace;
- Root tự chạy các safe verification command trên đúng candidate, không dùng
  exit code do worker tự khai;
- sau khi candidate pass, Root fast-forward vào target branch và chạy lại toàn
  bộ verification trước khi `ACCEPT`;
- root agent gửi correction cho cùng writer hoặc ghi `ACCEPT/REVISE/WAIT`;
- báo cáo cho người dùng theo ngôn ngữ nghiệp vụ của ClassHub.

Root Codex vẫn là orchestration engine: nó đọc yêu cầu, lựa chọn context và gọi
Herdr. `chiefctl` cung cấp các thao tác deterministic để tránh ghép task và gate
bằng tay; nó không phải một daemon hay một bộ lập lịch độc lập. Tuy nhiên Root
không được kết thúc lượt ngay sau khi giao việc: nó giữ một subscription Herdr
chạy trong execution session để tự được đánh thức khi worker bị nghẽn hoặc hoàn
thành.

## Model routing

Model và reasoning effort được quản lý tập trung tại
[`config/model-routing.json`](./config/model-routing.json). Cấu hình hiện tại:

- Chief of Staff: Terra / medium.
- Mọi worker role (writer, po, reviewer, explorer, gate): Luna / high,
  `danger-full-access`, approval policy `never`.

In lệnh để mở root Chief:

```bash
bin/chiefctl model-route --role chief --shell
```

In lệnh để khởi động một worker trong Herdr:

```bash
bin/chiefctl model-route --role writer --shell
```

Lệnh này luôn lấy model/effort từ config; không dùng Codex default toàn cục.
Đổi profile hoặc mapping role trong config sẽ áp dụng cho các agent khởi động
sau đó. Một root hoặc worker đang chạy giữ model/effort của lúc được mở; hãy
hand off tại checkpoint thay vì cố đổi model giữa phiên.

Worker được mở với:

```text
--sandbox danger-full-access --ask-for-approval never
```

Vì vậy worker có thể chạy command và sửa file trong worktree mà không chờ anh
click xác nhận. Đây là quyền thực thi kỹ thuật, không phải quyền mở rộng phạm vi:
task contract vẫn cấm push, deploy, production data, destructive cleanup và mọi
thay đổi ngoài `owns`.

Để Chief tự dùng profile này khi tạo worker:

```bash
bin/chiefctl launch-worker \
  --role writer \
  --name classhub-writer \
  --cwd /absolute/path/to/classhub-worktree \
  --workspace '<herdr-workspace-id>' \
  --repository /absolute/path/to/classhub-target
```

Thêm `--dry-run` để xem chính xác lệnh Herdr/Codex trước khi tạo pane. Sau
khi Herdr mở worker, Chief vẫn phải chờ worker sẵn sàng và đọc startup footer
để xác nhận model/effort thực tế trước khi gửi task.

Ngay khi worker chuyển sang `working`, Chief bắt buộc arm monitor chạy nền:

```bash
bin/chiefctl arm-monitor \
  --chief-pane '<chief-pane-id>' \
  --pane '<writer-pane-id>' \
  --timeout-ms 1800000
```

Với nhiều worker đang chạy song song, lặp `--pane` trong cùng lệnh. Monitor là
process tách khỏi lượt suy luận của model: nó subscribe `blocked` và `done`, rồi
dùng `herdr pane run` gửi attention prompt trở lại Chief. Vì vậy kể cả Chief đã
idle sau một progress update, event vẫn mở lượt mới để Chief tự xử lý. State và
log nằm dưới `.runtime/monitors/`. Sau mỗi event, Chief arm monitor mới cho các
pane còn `working`.

`watch-agents` vẫn dùng được khi Chief muốn chờ foreground trong cùng lượt,
nhưng không thay thế monitor nền.

## Khởi động

Root Codex phải được mở trong một Herdr-managed pane với working directory là
repo này để Codex tự nạp `AGENTS.md`.

Kiểm tra các thành phần cục bộ mà không điều khiển Herdr:

```bash
bin/chiefctl doctor
```

Trong Herdr-managed root pane, chạy mandatory live preflight:

```bash
bin/chiefctl doctor --live
```

Nếu preflight đạt, có thể giao trực tiếp một yêu cầu như:

```text
Sửa lỗi số buổi còn lại hiển thị sai khi học viên đổi gói giữa kỳ.
```

Root agent sẽ tự thực hiện intake, đọc đúng spec/rules, quyết định topology,
tạo task contract, điều phối qua Herdr và đóng quality gate trước khi báo cáo.

## Chuẩn bị contract bằng CLI

Root agent có thể tạo contract và rendered prompt bằng:

```bash
bin/chiefctl prepare-classhub \
  --task-id session-package-remaining \
  --lane high-risk \
  --objective "Correct remaining-session behavior after a package change" \
  --context "The class student list can show a stale remaining-session count" \
  --requirement "Show the current package remaining-session count" \
  --owns 'app/**' \
  --owns 'resources/**' \
  --owns 'tests/**' \
  --does-not-own 'database/migrations/**' \
  --verification 'bin/test-safe tests/Feature/SessionPackage' \
  --done-when "The relevant business regression is covered and passes"
```

Artifacts được ghi dưới `.runtime/classhub/<task-id>/` và không đi vào source
control. Trước khi giao writer, root phải ghi intake vào ClassHub harness và bổ
sung các instruction layer/spec liên quan.

## Acceptance gate

Worker tạo evidence và handoff bằng `taskctl.py`. Đây chỉ là claim. Root kiểm
tra claim bằng:

```bash
python3 herdr-orchestrator/taskctl.py verify-handoff \
  --task .runtime/classhub/<task-id>/<task-id>.task.json \
  --handoff .runtime/classhub/<task-id>/<task-id>.handoff.json
```

Sau đó Root tự chạy test trong writer worktree:

```bash
python3 herdr-orchestrator/taskctl.py root-verify \
  --task .runtime/classhub/<task-id>/<task-id>.task.json \
  --handoff .runtime/classhub/<task-id>/<task-id>.handoff.json \
  --worktree /absolute/path/to/writer-worktree \
  --phase candidate \
  --requirement-checked "<exact requirement>" \
  --done-checked "<exact done_when>" \
  --output .runtime/classhub/<task-id>/candidate.root-verification.json
```

Candidate pass vẫn chưa phải hoàn thành. Root phải xác nhận target branch còn ở
locked base, checkout sạch, fast-forward tới candidate và chạy lại cùng lệnh với
`--phase integrated` trên `/Users/danhloi/work/classhub`. `decision-create
--decision ACCEPT` bắt buộc tham chiếu integrated Root verification này.

Root vẫn phải trực tiếp đọc diff, đối chiếu spec và kiểm tra tác động
tenant/money/session/data. Việc truyền đầy đủ mọi `--requirement-checked` và
`--done-checked` là acknowledgement bắt buộc của Root, không phải bằng chứng do
worker cung cấp.

## Kiểm tra repo này

```bash
python3 -m unittest discover -s tests -v
```
