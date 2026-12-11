# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Kiều Đình Văn · MSSV: 2A202603376 · Máy đo (CPU, số lõi, OS, Python): Intel Core i5-11400H @ 2.70GHz, 6 lõi / 12 luồng, Windows 11 Home, Python 3.12.6

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

## Phần A: SLI, SLO và baseline

**A1.** Tôi theo dõi availability bằng tỉ lệ request thành công và latency bằng p95 TTFT ≤ 800 ms; `good_rate` là request vừa thành công vừa nằm trong ngưỡng TTFT. Tôi tách TTFT khỏi TPOT vì TTFT đo lúc người dùng nhận token đầu tiên (độ phản hồi ban đầu), còn TPOT đo tốc độ sinh các token tiếp theo. Gộp chúng thành một latency sẽ che khuất việc phản hồi đầu tiên chậm hay phần sinh câu trả lời chậm; p95 cũng cho thấy đuôi chậm mà giá trị trung bình có thể che đi.

**A2.** Từ 137 giá trị `ttft_ms` trong `results/baseline.requests.jsonl`, p95 nội suy tuyến tính là **187 ms**; `results/baseline.json` cũng ghi p95 **187 ms** (p50 141 ms, p99 281 ms). Hai cách khớp nhau trên mẫu baseline này.

**A3.** Availability SLO 99% cho phép lỗi 1% trong 30 ngày. Budget thời gian là `30 × 24 × 60 × 0,01 = 432 phút` (7,2 giờ). Ở tải 300 request/phút, tương đương `300 × 30 × 24 × 60 × 0,01 = 129.600` request lỗi trong cả cửa sổ 30 ngày.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook:

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0,7681 / 172 / 1,0 | 0,0 / – / 1,0 | 0,8519 / 203 / 1,0 |
| + `is_retryable` (429, 5xx, 504), `CircuitBreaker` 3 trạng thái, `max_attempts`=1 (`results/tune/b_hooks_only/chaos.json`) | 0,7681 / 172 / 1,0 | 0,0 / – / 0,13 | 0,8519 / 218 / 1,0 |
| + `fallback_model` = `fallback-small`, `max_attempts`=1 (`results/tune/b_fallback/chaos.json`) | 0,9275 / 172 / 1,217 | 1,0 / 78 / 1,145 | 0,8519 / 203 / 1,074 |
| + `max_attempts` = 2 (retry ngay, chưa backoff; `results/tune/b_immediate_retry/chaos.json`) | 1,0 / 172 / 1,29 | 1,0 / 94 / 1,203 | 0,8519 / 188 / 1,247 |
| + `backoff_base_s` = 0,3, `backoff_cap_s` = 0,3, `honour_retry_after` = False (`results/tune/b_backoff/chaos.json`) | 1,0 / 375 / 1,29 | 1,0 / 312 / 1,261 | 0,8519 / 297 / 1,296 |
| thử `honour_retry_after` = True, chờ đủ `retry-after` (`results/b3-honour/chaos.json`) | 1,0 / 344 / 1,29 | 1,0 / 313 / 1,232 | 0,8889 (good 0,8025) / 1140 / 1,37 |
| bản cuối (`results/chaos.json`) | 1,0 / 391 / 1,29 | 1,0 / 344 / 1,29 | 0,8519 / 312 / 1,296 |

**B2. Status nào retry, status nào không.** Tôi retry 429, 500, 502, 503 và 504 vì đây là các lỗi tạm thời: gửi lại sau một lúc hoặc chuyển sang fallback thì cùng request có thể thành công. 429 cho biết quota tạm hết và sẽ được nạp lại; 500 là lỗi nội bộ có thể hồi phục; 502 là lỗi tạm thời giữa gateway và upstream; 503 thường báo provider quá tải hoặc ngừng phục vụ; 504 là timeout nên lần sau có thể phản hồi kịp hơn.

Tôi không retry 400, 401, 403, 404 hay 422 vì đây thường là lỗi tất định: request sai format, key sai, thiếu quyền, sai đường dẫn hoặc dữ liệu không hợp lệ vẫn sẽ lỗi nếu gửi lại nguyên trạng. Retry 400/401 làm amplification tăng nhưng không làm success tăng. Theo `vlab/gateway.py:155`, breaker gọi `br.record(last_status == 200)`; vì thế các lần 401 lặp lại đều bị tính là thất bại và có thể làm breaker của model đang khỏe mở nhầm. Một loạt 401 từ cùng key sai cũng có thể giống hành vi dò hoặc lạm dụng thông tin xác thực với hệ thống bảo mật của provider.

Trong `errors`, retry lỗi 503 làm success tăng từ **0,7681** lên **1,0**, với amp **1,29** (`results/before/chaos.json` và `results/chaos.json`). Với p=0,2 và hai model, dự đoán cho k=2 là success `1 − 0,2⁴ = 0,9984`, amp `1 + 0,2 + 0,2² + 0,2³ = 1,2496`; k=1 lần lượt là 0,96 và 1,2, còn k=3 là 0,999936 và 1,249984. Vì vậy k=2 là nhỏ nhất đạt success dự đoán ≥0,97 mà amp ≤1,6; số đo amp 1,29 gần dự đoán.

**B3. Đánh đổi `retry-after` với TTFT ở `ratelimit`.** Khi không chờ `retry-after` (`results/tune/b_backoff/chaos.json`), success/good là **0,8519/0,8519**, p95 TTFT **297 ms**. Khi chờ đủ thời gian (`results/b3-honour/chaos.json`), success tăng lên **0,8889**, nhưng good giảm còn **0,8025** và p95 tăng lên **1140 ms**. `retry-after` ít nhất 1 giây, vượt ngân sách TTFT khoảng 456 ms đã tính ở B.2 và cả ngưỡng SLO 800 ms. Request chờ có thể thành công nhưng đến quá muộn nên không được tính là good; các request đó cũng đẩy p95 vượt SLO.

Tôi chọn `honour_retry_after = False`: SLO đo TTFT nên câu trả lời sau hơn một giây vẫn là vi phạm; fail nhanh để client/người dùng tự quyết định thử lại hay hiện thông báo, đồng thời tránh giữ kết nối và chiếm slot in-flight của gateway (liên quan đến load shedding ở Phần C). Mặt trái là retry sớm có thể lại nhận 429; amp `ratelimit` là **1,296**, tạo thêm tải lên provider đang quá quota. Nếu `retry-after` dài hơn ngân sách TTFT, một hướng khác là bỏ retry trên model đó và chuyển thẳng sang fallback; ngoài ra có thể xin tăng quota ITPM hoặc phân bổ quota theo tenant.

## Phần C: Công bằng giữa tenant và load shedding

**C1. Chọn rate và burst qua các lần thử.** Trong `results/baseline.requests.jsonl`, W trung bình theo `total_ms` là **408,41 ms** (137 request). Với 6 slot `main-large`, Little's law cho `λ_max = 6 / 0,40841 ≈ 14,69 req/s`, gần mức khoảng 15 req/s của lab. Ban đầu chọn rate 8 theo fairness (shop 5 req/s) nhưng bỏ sót chaos, nơi shop gửi 8 req/s; tại rate 8 và burst 2, bucket bị hụt khi Poisson tạo cụm 3–4 request. Log `results/tune/c_8_2_18/chaos-errors.requests.jsonl` và `chaos-outage.requests.jsonl` đều ghi 18 `tenant_rate_limit` trên 69 request; các request này bị bucket gateway chặn trước khi tới provider. Vì vậy đã nới thành `tenant_rate_per_s = 12`, `tenant_burst = 12`: rate có khoảng đệm trên 8 req/s, burst 12 hấp thụ cụm đến ngắn hạn. Bản cuối đạt shop good 0,9444 trong `results/fairness.json`.

Rate 12 cho phép tối đa 36 req/s qua ba bucket, nên không cắt tải offered 28 (khoảng 9,33 req/s mỗi tenant). Capacity 14,69 req/s chỉ tính 6 slot primary; fallback có thêm 12 slot và `max_inflight` shed phần request dư, nên không cần ép rate xuống theo primary-only capacity. Burst là dung lượng token bucket, không phải bảo đảm slot provider riêng cho tenant.

**C2.** 503 sớm so với xếp hàng, số `shop`/`noisy` trước và sau:

| Policy | shop good / p95 TTFT | noisy good |
|---|---|---|
| starter (`results/before/fairness.json`) | 0,1111 / 9984 ms | 0,059 |
| sau phần B, chưa có bucket, retry/breaker/fallback không cứu được (`results/tune/c_no_bucket/fairness.json`) | 0,1389 / 9781 ms | 0,0557 |
| rate 8, burst 2, max_inflight 18 (`results/tune/c_8_2_18/fairness.json`; bucket chặn 18/69 `errors` và `outage`) | 1,0 / 203 ms | 0,2656 |
| rate 12, burst 12, max_inflight 18 (`results/tune/c_12_12_18/`; chaos errors/outage 1,0/1,0; ramp@28 10,0 / max 17,0) | 0,8056 / 844 ms | 0,3574 |
| rate 12, burst 12, max_inflight 6 (`results/tune/c_12_12_6/`; chaos errors/outage 0,942/0,971; ramp@28 13,5 / max 13,5) | 0,7222 / 157 ms | 0,3246 |
| bản cuối (`results/fairness.json`) | 0,9444 / 421 ms | 0,4066 |

Các lần thử cho thấy cap quá cao để lại hàng đợi (với cap 18, lượt tuning này có p95 ramp@28 906 ms), còn cap 6 shed quá tay: p95 chỉ 172 ms nhưng fairness shop còn 0,7222 và errors 0,942. Tôi chọn 12; kết quả chạy cuối đạt fairness shop 0,9444, errors/outage đều 1,0, goodput ramp@28 đạt đỉnh 16,83 và p95 500 ms. Request đang ngủ backoff vẫn chiếm in-flight (`vlab/gateway.py:134-151`): gateway tăng inflight trước vòng retry và chỉ giảm sau khi hoàn tất, nên cap 6 còn khiến request mới bị shed trong lúc retry chờ. Theo ngân sách TTFT, thời gian chờ tối đa xấp xỉ `800 − 172 = 628 ms`; với 6 slot, một slot rảnh trung bình mỗi `408/6 ≈ 68 ms`, tương đương khoảng `628/68 ≈ 9,2` vị trí chờ. Cap 12 giữ hàng đợi ngắn; kết quả final đáp ứng fairness, chaos và ramp. Các lượt tuning nằm dưới `results/tune/`; độ dao động giữa lượt cũng cho thấy cần đối chiếu với lần chạy chốt.

**C3. Token bucket nhiều replica và production.** Bucket trong bộ nhớ của từng replica không tạo được quota toàn cục: tenant có thể nhận gần `replicas × rate` nếu load balancer phân tán request. Production có thể dùng Redis với một script Lua nguyên tử cho cả thao tác đọc số token hiện tại, tính refill theo thời gian, trừ lượng dùng và ghi trạng thái mới. Nếu tách các bước thành lệnh riêng, hai replica có thể cùng đọc thấy còn một token rồi đều cho request qua, vượt quota. Giới hạn nên tính theo **LLM token**, không theo request: request 50 input token và request 5000 input token tiêu thụ quota rất khác nhau. Provider lab giới hạn ITPM; log có `input_tokens` và `output_tokens`, có thể dùng để đo và áp quota token (đặc biệt input token theo giới hạn provider), đồng thời theo dõi token và 429 theo tenant.

## Phần D: Capacity, đầu gối, Little's law

**D1. Đầu gối trước và sau.** Ở starter, good rate xuống dưới availability SLO 0,99 từ bậc 16; p95 khi đó 765 ms. Từ bậc 20, goodput sụp còn 7,17 rồi 3,0 ở bậc 28, trong khi p95 lên 5187 ms (`results/before/ramp.csv`). Tải ramp là open-loop: request vẫn đến theo nhịp offered dù server chậm. Khi tải vượt capacity, hàng đợi tiếp tục phình, nên nhiều request cuối cùng vẫn thành công nhưng TTFT vượt SLO; provider tốn công xử lý chúng nhưng chúng không được tính là good. Vì vậy goodput giảm thay vì chỉ đi ngang. Với policy cuối, `results/ramp.csv` cho thấy goodput giữ quanh 16,3–16,8 req/s từ bậc 16 đến 28; tại bậc 28 goodput 16,83 và p95 500 ms. Rate 12 không cắt tải ở bậc 28; `max_inflight = 12` chặn hàng đợi dài. Meta ghi bậc đầu tiên dưới availability SLO là 16 (good rate 0,9524), dù TTFT vẫn dưới 800 ms: đây là vi phạm availability chứ không phải TTFT.

| offered (req/s) | starter goodput / p95 TTFT (`results/before/ramp.csv`) | bản cuối goodput / p95 TTFT (`results/ramp.csv`) |
|---:|---|---|
| 4 | 3,5 / 172 | 3,5 / 172 |
| 8 | 6,33 / 203 | 6,33 / 219 |
| 12 | 11,83 / 375 | 11,83 / 375 |
| 16 | 16,67 / 765 | 16,67 / 469 |
| 20 | 7,17 / 1531 | 16,33 / 484 |
| 24 | 7,33 / 3172 | 16,67 / 500 |
| 28 | 3,0 / 5187 | 16,83 / 500 |

**D2. Kiểm Little's law.** `main-large` có S=6 slot; với W=0,408 s thì `S/W = 6/0,40841 ≈ 14,69 req/s`. `max_goodput_rps = 16,83` cao hơn khoảng 2,14 req/s (15%). Ước tính 14,69 chỉ tính primary; `fallback-small` có thêm 12 slot và hoàn thành một phần request, giúp tổng goodput cao hơn. Đây là xấp xỉ vì hai model có thời gian phục vụ khác nhau, retries/backoff kéo dài thời gian request trong gateway, và goodput được đo hữu hạn (`results/ramp_meta.json`).

**D3. Số replica cho 60 req/s.** Nút cổ chai là slot provider. Lấy goodput đỉnh 16,83 req/s mỗi bộ provider (`results/ramp_meta.json`), `ceil(60/16,83) = 4` provider replica là mức tối thiểu theo scale tuyến tính; tôi chọn **5 provider replica** để có công suất danh nghĩa khoảng 84 req/s và gần 29% dư địa. Gateway nhẹ hơn nhưng vẫn cần ít nhất **2 gateway replica** để có dự phòng và phân tải. Giả định mỗi provider replica có slot và quota riêng, traffic được phân đều, và sức tải tăng tuyến tính; cần kiểm tra lại bằng load test production. Với nhiều gateway replica, bucket trong bộ nhớ không còn là quota toàn cục, nên cần quota token dùng chung nguyên tử như mô tả ở C3.

## Phần E: Cảnh báo, runbook, postmortem

**E1. Ngưỡng và error budget.** Mức tiêu thụ trong cửa sổ dài tính bằng `burn × cửa sổ dài / 720 h`.

| Rule | Severity | Cửa sổ dài / ngắn | Ngưỡng | % budget trong cửa sổ dài | Phát hiện sau (`results/alerts.json`) |
|---|---|---:|---:|---:|---:|
| fast_burn | page | 60 / 5 phút | 14,4× | 2% | 34 phút |
| slow_burn | page | 360 / 30 phút | 6× | 5% | 273 phút |
| chronic | ticket | 4320 / 360 phút | 2× | 20% | 4271 phút |

Ở burn 14,4×, ngân sách 30 ngày sẽ hết sau `30/14,4 ≈ 2,08 ngày`; đây là tốc độ đủ khẩn để page. Ở 6×, budget hết trong 5 ngày, vẫn cần page để hành động sớm. Ở 2×, budget hết trong 15 ngày; đây là vấn đề kéo dài nhưng ít khẩn cấp nên ticket là phù hợp. Cửa sổ dài chống ồn: blip 30× trong 3 phút có trung bình `30×3/60 = 1,5×` trên 60 phút, thấp hơn 14,4×; spike 5× trong 1 phút chỉ còn `5/60 ≈ 0,083×`. Replay xác nhận `blip_paged: False`, `noise_pages: 0` (`results/alerts.json`). Cửa sổ ngắn giúp điều kiện alert hạ nhanh sau khi sự cố kết thúc; chỉ cửa sổ dài 60 phút có thể còn giữ trung bình trên ngưỡng thêm một lúc.

Độ trễ phát hiện khớp gần với phép tính: fast burn cần `14,4/25 × 60 ≈ 35` phút (đo 34), slow burn cần `6/8 × 360 = 270` phút (đo 273). Điểm yếu là chronic ở burn 2× đúng bằng ngưỡng, ticket chỉ bắn ở phút 4271 trên cửa sổ 4320 phút nên gần hết kỳ mới báo, không có lề an toàn. Triển khai thật có thể hạ ngưỡng hoặc rút ngắn cửa sổ dài; ở bài này giữ cấu hình để đạt yêu cầu mà không tạo ticket nhiễu. Replay cho thấy chronic có ticket, không page; sự cố fast burn tiêu thụ **4,66%** budget theo `results/alerts.json`.

**E2. Runbook cho page `fast_burn`:**

- **Cảnh báo / ý nghĩa:** Rule `fast_burn` kích hoạt khi burn vượt 14,4× đồng thời trên cửa sổ dài 60 phút và ngắn 5 phút. Đây tương đương tiêu **2% budget mỗi giờ**; nếu tiếp diễn, budget 30 ngày hết trong khoảng **2,08 ngày**.
- **Triệu chứng:** Người dùng có thể gặp nhiều lỗi 503/429/502/504, chat không trả lời hoặc trả lời chậm; p95 TTFT tăng và good rate giảm.
- **Xem gì trước:** Mở dashboard SLI (good rate, p95 TTFT, error budget, burn theo hai cửa sổ) rồi đọc `*.requests.jsonl`. Dùng `status` để phân loại lỗi; `reason` để phân biệt lỗi provider (`provider_503`, `provider_429`) với gateway (`breaker_open`, `shed`, `tenant_rate_limit`); `tenant` để xem một tenant hay toàn hệ thống; `model` và `fallback` để biết primary hay fallback đang phục vụ; `attempts` để nhận ra retry/amplification; `ttft_ms` và `total_ms` để xác định latency; `input_tokens` để phát hiện prompt dài tiêu hao ITPM; `correlation_id` để nối sang span theo `trace_id`. Trong `*.spans.jsonl`, so `gen_ai.request.model` với `gen_ai.response.model` (khác nhau nghĩa là fallback), đồng thời xem `http.response.status_code`, `app.tenant`, `app.attempts`, `gen_ai.usage.input_tokens`. Chẩn đoán theo thứ tự: lỗi ở provider hay gateway? Dồn vào một tenant hay tất cả? Ảnh hưởng một model hay cả hai? Kiểm tra `/healthz` cho liveness (process còn sống) và `/readyz` cho readiness (gateway còn nhận traffic hay đang drain).
- **Giảm thiểu theo thứ tự:** (1) Nếu `provider_503`/`breaker_open`, kiểm tra breaker đã mở chưa và fallback có gánh được không (`fallback_share`); theo dõi good rate và p95 sau chuyển hướng. (2) Nếu tải lệch một tenant và `tenant_rate_limit` đang thấp, siết bucket riêng tenant đó; xác nhận 429 tập trung ở tenant đó và shop/tenant khác hồi phục. (3) Nếu provider trả 429, giảm retry, chuyển sang fallback khi phù hợp hoặc xin tăng quota; kiểm tra 429 và amp giảm. (4) Nếu quá tải chung (`shed` và TTFT tăng), hạ `max_inflight` hoặc scale thêm replica; xác nhận p95/good rate cải thiện và số shed không gây lỗi diện rộng. **Không tăng `max_attempts` khi provider yếu:** retry làm amplification và tải tăng; trong B, retry có ích với 503 (errors success 0,7681 lên 1,0, amp 1,29), nhưng retry thêm khi đang quá tải có thể khuếch đại áp lực và kéo dài TTFT.
- **Khi nào escalate, cho ai:** Nếu sau 15 phút xử lý mà burn chưa giảm hoặc user impact lan rộng, báo SRE lead và đội provider; liên hệ chủ tenant nếu log cho thấy lỗi tập trung theo tenant. Một sự cố fast burn kéo dài một giờ tiêu 4,66% budget (`results/alerts.json`). Báo quản lý khi budget còn dưới 50% hoặc dự báo sẽ cạn trước kỳ đánh giá tiếp theo.
- **Khi nào đóng:** Alert có thể tự hết khi điều kiện cửa sổ 5 phút xuống dưới ngưỡng, nhưng chỉ đóng sự cố sau khi burn 60 phút xuống dưới 1×, p95 TTFT và good rate ổn định trong ít nhất 30 phút, breaker đóng và traffic đã trở về primary khi primary khỏe. Ghi lại phần budget đã tiêu; mở postmortem nếu sự cố tiêu thụ trên 2% budget hoặc gây ảnh hưởng khách hàng đáng kể.

**E3. Postmortem sự cố `fast_burn`**

- **Tóm tắt:** Ngày thứ 6, lúc 10:00, provider gặp lỗi một phần trong 60 phút, khiến 25% request lỗi (burn 25×). Rule `fast_burn` phát page lúc 10:34; lỗi trở về nền lúc 11:00 (`results/alerts.json`).
- **Tác động:** Sự cố tiêu 4,66% error budget, tương đương `0,0466 × 432 ≈ 20,1 phút` trong budget 432 phút ở A3. Với tải giả định 300 request/phút, số lỗi ước tính là `300 × 60 × 0,25 = 4500` request; đây là ước tính vì kết quả replay không ghi tổng số request tuyệt đối. Giả định lỗi provider ảnh hưởng mọi tenant. Người dùng chịu lỗi khoảng 34 phút trước khi page.
- **Timeline:** 10:00 lỗi bắt đầu (đo từ replay); 10:34 page; 10:3x on-call mở runbook E2, xem `status`/`reason` và xác định lỗi provider (giả định); 10:4x kiểm tra fallback/breaker và giảm tải hoặc chuyển traffic phù hợp (giả định); 11:00 tỉ lệ lỗi trở về nền (mốc replay); 11:xx xác nhận burn 60 phút <1×, p95/good rate ổn định, breaker đóng rồi đóng sự cố (giả định theo tiêu chí E2).
- **Nguyên nhân gốc giả định:** Provider trả 503 cho khoảng 25% request. Retry và fallback không che hết tác động vì fallback chỉ được gọi sau khi primary hết lượt thử; breaker chỉ mở sau N lỗi liên tiếp. Với lỗi rải rác ở mức 25%, chuỗi lỗi liên tiếp đủ dài để mở breaker có thể không thường xuyên xuất hiện, nên một phần request vẫn chờ/thử primary và thất bại.
- **Điều làm tốt:** Page đã phát; replay không có page nhiễu (`noise_pages: 0`); runbook E2, retry và fallback đã có.
- **Điều cần cải thiện:** Page sau 34 phút đồng nghĩa người dùng chịu lỗi hơn nửa giờ; phép tính E1 `14,4/25 × 60 ≈ 35` phút giải thích độ trễ. Breaker dựa trên lỗi liên tiếp chưa nhạy với lỗi rải rác, và dashboard cần phân rã lỗi theo `reason` để phân biệt provider với gateway nhanh hơn.
- **Action item:**

  | Việc | Chủ sở hữu | Hạn |
  |---|---|---|
  | Đánh giá cửa sổ ngắn hơn cho page và kiểm tra lại noise trong replay | SRE on-call lead | 2 tuần |
  | Đánh giá breaker theo tỉ lệ lỗi trong cửa sổ, có ngưỡng và thời gian phục hồi | Nhóm gateway | 3 tuần |
  | Thêm dashboard/alert phân rã theo `reason`, tenant, model và fallback share | Nhóm observability | 2 tuần |
  | Xác nhận quota, mã lỗi và tín hiệu outage với provider; diễn tập chuyển fallback | Nhóm provider | 4 tuần |

## Ghi chú dùng AI

**Công cụ:** Claude Code (mô hình Claude Opus 5.5), chạy trong VS Code trên repo này. Không đưa key, token hay dữ liệu thật vào prompt.

**AI đã làm:**

- Giải thích khái niệm (full jitter, breaker ba trạng thái, token bucket, Little's law, burn rate nhiều cửa sổ) và lập kế hoạch làm bài theo các checkpoint.
- Viết phần **cơ chế** của các hook trong `submission/policy.py`: `is_retryable`, `backoff_delay` (full jitter, cap, tuỳ chọn chờ `retry-after`), `CircuitBreaker`, `TokenBucket`, `should_shed`, cùng các khoá bổ sung trong `CONFIG` (`backoff_base_s`, `backoff_cap_s`, `honour_retry_after`, `shed_p95_ttft_ms`). Lúc viết, các khoá này để ở giá trị starter hoặc tắt.
- Chạy các lệnh `lab.py` (baseline, chaos, fairness, ramp, burn, all, kèm `--out` cho `results/before/`, `results/b3-honour/`, `results/tune/b_backoff/`), đọc kết quả và chép số đo vào các bảng B1, C2, D1.
- Viết hai script nháp ngoài repo: mô phỏng token bucket với tải Poisson (để ước lượng tỉ lệ request bị chặn theo rate/burst) và đối chiếu mọi con số trong báo cáo với `results/`.
- Góp ý bản nháp các câu A–E (thiếu số, thiếu đường dẫn, thiếu cơ chế) và đưa khung đề mục cho runbook, postmortem.
- Xử lý lỗi kỹ thuật: tệp frozen bị `labkit` báo lệch hash do Git đổi LF thành CRLF (đặt `core.autocrlf=false` cho repo và checkout lại, nội dung không đổi); dọn comment và lỗi mã hoá ký tự trong `policy.py`.

**Tôi tự làm:** chọn mọi giá trị trong `CONFIG` và luật trong `alerts.json` bằng tính toán của mình: bảng k = 1, 2, 3 cho `max_attempts`, ngân sách 456 ms cho backoff cap, chọn không chờ `retry-after`, rate/burst theo tải `shop` 8 req/s, `max_inflight` theo `628/68`, bảng burn rate và ba luật cảnh báo. Khi một lựa chọn trượt ngưỡng (rate 8/burst 2, `max_inflight` 18 và 6), tôi đọc nguyên nhân từ log rồi chọn lại. Tôi viết các câu trả lời A1–E3 và chịu trách nhiệm về nội dung cuối cùng.

**Cách kiểm lại:** tự tính lại p95 TTFT và W từ `results/baseline.requests.jsonl` để khớp `results/baseline.json`; so dự đoán amplification (1,25) với số đo (1,29); đối chiếu tự động mọi con số trong báo cáo với các tệp trong `results/` (những số không có trong tệp đều là phép tính có ghi công thức); chạy lặp fairness, chaos, ramp để xem độ dao động; chạy `python -m labkit` trước khi nộp.
