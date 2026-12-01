# Báo cáo Lab Day 17 — Agent Knowledge Base

**Họ tên:** Nguyễn Công Quân · **MSSV:** 2A202603675 · **Provider / model:** `LLM_PROVIDER=openai`, `MODEL_STRONG=gpt-4.1`, `MODEL_FAST=gpt-4.1-mini` · giá: strong $2 / $8, fast $0.40 / $1.60 mỗi 1M token vào / ra (giá niêm yết OpenAI, đặt trong `.env`)

## 0. Đọc repo (mục 0.1)

1. **Công bằng:** mọi hệ thống gọi chung `llm.chat()` (cùng client, model, `max_tokens`) và cùng `flat_rag.generate()` với `ANSWER_SYSTEM`; chỉ *context* khác. Cache theo hash nội dung nên chạy lại cho cùng kết quả, cache hit vẫn cộng latency gốc. **Token song song:** `Usage` là thread-local; `llm.imap` cho mỗi worker một counter mới rồi `_merge` (có lock) vào counter của thread gọi. `run_one` reset counter trước/sau và gọi judge *sau* khi chốt usage, nên chi phí judge không tính vào hệ thống.
2. **Metadata trang:** `url, title, section, prev, next, links, symbols` + `markdown` (`slug` = tên tệp). `prev/next` → cạnh `NEXT` (Part 5) và trang kế tiếp trong `follow_links` (Part 3); `links` → `LINKS_TO` (Part 5) và `follow_links`; `symbols` → `MENTIONS`/`MEMBER_OF` (Part 5), từ đó thành seed và `RELATED` cho GraphRAG (Part 6).
3. **Loại câu (25):** single_hop 13, multi_hop 4, cross_component 3, aggregation 2, unanswerable 2, conflict 1. Dự đoán trước khi chạy: flat thua ở **conflict** (q11) và **cross_component/multi_hop** (gold rải 2–3 trang). Kết quả ở mục 7: dự đoán **sai** — flat ngang hoặc hơn mọi hệ thống.

## 1. Khám phá corpus

| Section | Trang | Section | Trang | Section | Trang |
|---|---|---|---|---|---|
| timeline-js | 24 | features | 12 | integrations | 6 |
| timeline-react | 21 | installing | 10 | about | 5 |
| examples | 13 | basics | 8 · best-practices 7 | graph-nexus / site | 3 / 1 |

110 trang, 443 612 ký tự. **Dài nhất:** `graph-nexus-timeline-js-api` (41 246), `timeline-react-api` (34 757), `graph-nexus-api` (19 027). **Ngắn nhất:** `examples-teammessages` (105), `examples-projecttimeline` (119), `examples-servicemap` (121). **Cặp gần trùng** (Jaccard shingle-5 ≥ 0,5, khác section): **16**, tất cả `timeline-react-*` ↔ `timeline-js-*`. **Symbol:** 266 symbol, nhưng 76/110 trang không có symbol nào; nhiều nhất `Chart.load` (12 trang), `Chart.layout` (10), `Chart.foreground` (8), `Chart.merge`/`setProperties`/`options`/`Graph.neighbours`/`Chart.expand` (6).

**Nhận xét.** (i) 45 trang (41%) là hai bản Timeline gần như trùng, nên top-k dễ bị lấp bởi hai chunk giống hệt. (ii) Thông tin rải nhiều trang và mâu thuẫn: q11 cần `features-pdf-export` ("Dependencies: None") *và* `about-security`/`third-party-libraries` ("PDF export uses PDFKit"). (iii) Ba trang API rất dài, nhắc tới mọi thứ, vừa "hút" BM25 vừa là hub trong đồ thị.

## 2. Chunking, BM25, flat RAG

`fixed`: 499 chunk (1200 ký tự, overlap 200) · `heading`: 809 chunk (median 386, max 2077). Gold-page trong top-6 (BM25, 23 câu có gold):

| Câu hỏi | Gold page | `fixed` top-6 (hạng gold đầu) | `heading` top-6 |
|---|---|---|---|
| q06 multi_hop | self-links, graph-centrality | 2/2 (hạng 2) | 2/2 (hạng 1) |
| q09 cross_component | map-mode, combos | 1/2 (hạng 2) | 1/2 (hạng 1) |
| q10 cross_component | 3d-view, map-mode | 1/2 (hạng 3) | 1/2 (hạng 1) |
| q11 conflict | pdf-export, about-security, third-party-libraries | **2/3** (hạng 2) | **3/3** (hạng 1) |
| q13 single_hop | timeline-js-migration | 1/1 (hạng 2) | 1/1 (hạng 1) |
| q18 multi_hop | deprecation-process, upgrading | 1/2 (hạng 2) | 1/2 (hạng 4) |
| **Tổng 23 câu** | 34 trang gold | **30/34 = 88%** | **31/34 = 91%** |

`heading` hơn nhẹ về recall (q11) và rõ hơn về **thứ hạng**: gold lên hạng 1 ở q06, q09, q10, q11, q13; chỉ thua ở q07 và q18. Với "How do I check WebGL support?", `heading` trả về đúng chunk `WebGL > How to check if your environment supports WebGL` ở hạng 1, còn `fixed` chỉ có `webgl#0` (phần mở đầu).

**Breadcrumb và tokenizer.** Breadcrumb `Title > H2 > H3` lặp từ khoá chủ đề trong *mỗi* chunk: chunk "Dependencies" của trang PDF Export vẫn chứa "PDF Export", nên khớp được "PDF export … library" dù thân đoạn chỉ có "None. The PDF writer is built in". Chunk nhỏ cũng giảm `|D|`, nên chuẩn hoá độ dài của BM25 không phạt đoạn đúng. Tokenizer tách `GraphNexus.webGLSupport()` → `graphnexus.webglsupport, graphnexus, webglsupport, graph, nexus, web, gl, support` (`setMapMode` → `set map mode`), nên câu hỏi bằng ngôn ngữ tự nhiên khớp được tên API.

## 3. Agentic loop

Judge (fast) nhận câu hỏi, evidence, các slug đã có và lịch sử hành động. Parse an toàn: JSON hỏng → `answer`; `sufficient=true`, action lạ hoặc thiếu `arg` → `answer`. Loop dừng khi (1) judge chọn `answer`, (2) hành động không thêm evidence (kẹt), (3) hết `max_steps`; trường `stop` ghi lý do.

| Câu | Bước | Chuỗi hành động | Dừng vì |
|---|---|---|---|
| q10 "3D view + map mode?" (judge fast) | 1 | search ban đầu → `answer` | sufficient |
| "Security page links to which pages?" (**judge strong**) | 3 | `open_page(about-security)` +1 → `follow_links(about-security)` +1 → `answer` | sufficient |
| q24 license cost (judge fast) | 2 | `search(commercial Nexus license cost…)` +1 → **lặp lại đúng query** +0 | stuck → "The documentation does not cover this." |

- **Chi phí so với flat:** agentic 2,04 lời gọi/câu so với 1,0 (+1 lời gọi judge), 1688 so với 1069 token/câu (+58%). Nhưng chi phí lại **thấp hơn** ($0,00228 so với $0,00255) vì judge chạy trên fast model và search ban đầu lấy k=4 thay vì 6, nên context của strong model nhỏ hơn.
- **Judge fast quá dễ dãi:** 23/25 câu dừng ở bước 1 với `sufficient=true`, kể cả q11 (agentic chỉ có 2/3 trang gold). Trong 6 câu thử thêm, judge fast **chưa lần nào** chọn `follow_links`. Có 3 lần judge báo "đủ" nhưng generator lại trả lời "does not cover" (false positive). q24 cho thấy judge lặp lại query dù prompt đã cấm; điều kiện "kẹt" chặn được vòng lặp này. Đổi judge sang gpt-4.1 thì nó đi nhiều bước đúng hướng (search → open_page → answer; open_page → follow_links → answer), đổi lại tốn 4 lời gọi và khoảng 3700–5100 token.

## 4. Compiled wiki

- 110 ghi chú trang (fast) + 22 bài chủ đề (strong); 16 trang `timeline-react-*` được gộp về `timeline-js-*`; 6 dòng `CONFLICT:` trong `_lint.md`.
- **Dòng tìm được** (`export.md`): *"CONFLICT: [graph-nexus-features-pdf-export] states that PDF export requires **no dependency**, while [graph-nexus-integrations-third-party-libraries] says PDF export **optionally uses PDFKit and SVG-to-PDFKit**…"*
- **Kiểm tra trên trang gốc:** `features-pdf-export` mục *Dependencies*: "None. The PDF writer is built into Nexus, so there is nothing extra to install". `about-security`: "Using PDF chart export **requires** importing PDFKit and optionally SVG-to-PDFKit as third-party plugins". `third-party-libraries`: "PDF export uses PDFKit and can also use SVG-to-PDFKit". Mâu thuẫn là có thật. Tuy nhiên wiki **làm mềm** nó: chữ "optionally" vốn chỉ đi với SVG-to-PDFKit bị gán cho cả PDFKit, và nguồn rõ nhất (`about-security`) không được trích. Hệ quả là câu trả lời q11 của wiki nghiêng về "không cần thư viện" (0,5 điểm). Một số dòng CONFLICT khác là giả, ví dụ `getting-started` ("no dependency" so với "cần cấu hình đường dẫn asset").
- **Chi phí index wiki:** 132 lời gọi, 199 416 token vào / 52 372 token ra, 782 s LLM, **$0,445**.

## 5. Knowledge graph

Đồ thị đầy đủ: **1294 node / 4758 cạnh** (bản `--no-llm`: 398 / 1398).

| Loại node / quan hệ | Số lượng | Lớp |
|---|---|---|
| Page / Section / Symbol / Object | 110 / 11 / 266 / 11 | deterministic |
| MENTIONS / LINKS_TO / MEMBER_OF / IN_SECTION / NEXT | 434 / 347 / 256 / 110 / 95 | deterministic |
| Value / Feature / Option / Component / Method / Library / Event / Mode | 220 / 188 / 167 / 107 / 88 / 59 / 39 / 28 | llm (thực thể) |
| REQUIRES / CONFIGURED_BY / PART_OF / DEFAULT_IS / ALTERNATIVE_TO / INCOMPATIBLE_WITH / REPLACED_BY / IGNORES | 316 / 313 / 247 / 129 / 85 / 50 / 19 / 12 (= 1171 triple) | llm |
| MENTIONED_IN / RELATED | 1461 / 884 (156 khi `--no-llm`) | derived |

- **Triple bị loại:** model trả 1211 triple, giữ 1171. Bị loại vì **sai ontology 2,6%** (32) và **sai evidence 0,7%** (8). Chi phí index graph: 110 lời gọi, 118 906 / 82 450 token, **$0,897**.
- **3 triple hữu ích nhất:** `3D view -[INCOMPATIBLE_WITH]-> map mode` [3d-view] "Map mode is always 2D: `view3d` is ignored while a map is shown" (q10). `PDF export -[REQUIRES]-> PDFKit` [about-security] (một phía của q11). `map mode -[INCOMPATIBLE_WITH]-> combo().open` [basics-map-mode] (q09).
- **Triple sai lọt lưới:** `GraphNexus -[REQUIRES]-> PDF export` [installing-…-webpack], evidence "Nexus also includes extra dependencies for map mode and PDF export". Câu trích là thật nên `evidence_ok` cho qua, nhưng quan hệ bị **đảo chiều** và nói sai nghĩa (PDF export mới là thứ cần dependency). Bộ lọc chỉ kiểm tra câu trích *có tồn tại* trong trang, không kiểm tra nó *có ủng hộ* quan hệ hay không. Lỗi cùng loại: `Chart.export -[ALTERNATIVE_TO]-> PDF export`, với evidence chỉ là "see a separate PDF Export page".

## 6. GraphRAG

Seed = nhãn Symbol/Entity khớp nguyên từ trong câu hỏi (ưu tiên nhãn dài, che phần đã khớp, tối đa 8) + trang của top-3 chunk BM25. Expand BFS 2 hop theo cả hai chiều, bỏ `IN_SECTION/NEXT/MEMBER_OF`, không đi xuyên node bậc > 40 (trừ seed). Trang được xếp hạng theo số fact trích dẫn + điểm BM25 chuẩn hoá. Nếu chỉ dùng số fact, trang hub `graph-nexus` thắng và recall của graph chỉ đạt 86%; kết hợp cả hai thì đạt **96%**.

- **q11:** seed = `ent:pdf export`, `ent:require`, `ent:nexus`, `ent:party` (thực thể rác do LLM sinh ra, khớp với các từ thường trong câu hỏi) + 3 trang BM25 (`third-party-libraries`, `about-security`, `architecture`). Subgraph **211 node / 477 cạnh**; passage: `about-security`, **`features-pdf-export`**, `third-party-libraries`, `architecture`, `graph-nexus`, `importing` → **3/3 trang gold**. Flat top-6 cũng có 3/3 (`third-party-libraries`, `about-security`, `architecture`, `graph-nexus`, `chart-export`, `pdf-export`). Trong số facts có cả `core library -[DEFAULT_IS]-> no third-party dependencies` lẫn `PDF export -[REQUIRES]-> PDFKit`, nhưng không có triple nào cho câu "Dependencies: None" của trang PDF Export. Generator vẫn chọn một phía (0,5 điểm).
- **Bỏ hub cut-off:** q11 211 → 578 node (477 → 1603 cạnh), nhưng top-40 fact và 6 trang **giữ nguyên**, vì xếp hạng fact đã lọc nhiễu. Trên đồ thị `--no-llm` thì khác: q11 22 → 122 node và **mất `about-security`**. Ngược lại ở q18, bỏ cut-off (121 → 476 node) lại **kéo được `about-deprecation-process`** (trang gold mà graph bỏ lỡ, nên chỉ được 0,5) qua hub. Cut-off giữ subgraph gọn nhưng có lúc chặn mất đường đi đúng. Hub lớn nhất: `page:graph-nexus-api-signatures` (bậc 164), `basics-combos` (93), `basics-map-mode` (84).

## 7. Benchmark

| system | accuracy | gold-page recall | latency (s) | LLM calls | tokens in / out | cost / q (USD) | errors |
|---|---|---|---|---|---|---|---|
| closed_book | 42% | 0% | 1.66 | 1.0 | 52 / 73 | 0.0007 | 0 |
| flat | 96% | 93% | 2.02 | 1.0 | 1000 / 69 | 0.0026 | 0 |
| agentic | 96% | 92% | 2.74 | 2.0 | 1596 / 92 | 0.0023 | 0 |
| wiki | 82% | 91% | 1.33 | 1.0 | 1794 / 63 | 0.0041 | 0 |
| graph | 94% | 96% | 1.46 | 1.0 | 2533 / 72 | 0.0056 | 0 |
| hybrid | 96% | 98% | 1.73 | 1.0 | 2561 / 69 | 0.0057 | 0 |

Theo loại câu (flat / agentic / wiki / graph / hybrid): single_hop 100/100/88/100/100 · multi_hop 100/100/88/88/100 · cross_component 100/100/67/100/100 · aggregation 75/75/50/75/75 · conflict 50 cho mọi hệ thống · unanswerable 100 cho mọi hệ thống trừ closed_book (50). Nhóm khó `multi_hop + cross_component + conflict` (n=8): flat = agentic = hybrid 93,8%, graph 87,5%, wiki 75% → **không đạt bonus** "graph thắng ≥ 15 điểm".

1. **Ai thắng từng loại.** flat, agentic và hybrid hoà ở mọi loại, có điểm từng câu giống hệt nhau. Corpus nhỏ, câu hỏi gọi đúng tên API, nên BM25 + heading chunk đã đưa gold vào top-6 ở 93% trường hợp. graph thua đúng 1 câu: **q18** (0,5), vì seed BM25 rơi vào `timeline-js-alpha-beta-features` và hub cut-off chặn `about-deprecation-process`, nên câu trả lời thiếu "six months notice". wiki thua ở chi tiết: **q21** (danh sách ngôn ngữ WebGL không hỗ trợ) và **q03** (layout mặc định "organic") đều bị mất khi nén thành tối đa 10 fact/trang, nên wiki trả lời "does not cover". **q07** (aggregation): mọi hệ thống trừ wiki chỉ được 0,5, vì bỏ sót dòng "betweenness … directed:true". **q11** (conflict): **mọi** hệ thống chỉ được 0,5 dù flat, graph và hybrid đều có đủ 3/3 trang gold; generator luôn chọn một phía.
2. **Recall có giải thích accuracy không?** Chỉ một phần. Recall 0% giải thích closed_book. Nhưng có nhiều trường hợp **recall 100% mà vẫn sai**: q11 (flat, graph, hybrid), q07 (flat, agentic, graph, hybrid), và wiki q06, q08, q09, q11, q21. Riêng wiki q09 có recall 1,0 nhưng điểm 0: recall của wiki tính theo slug được trích *trong* bài wiki, nên trang có mặt nhưng chi tiết "combo đóng lại khi chuyển sang map mode" đã mất lúc biên dịch. Ngược lại, graph q18 có recall 0 vẫn được 0,5 nhờ trang `alpha-beta-features` cũng nói về deprecation.
3. **Điểm hoà vốn.** Công thức: số câu = chi phí index / (chi phí mỗi câu của flat − chi phí mỗi câu của hệ thống). wiki tốn $0,0041/câu, graph $0,0056 và hybrid $0,0057, đều **đắt hơn** flat ($0,0026) và agentic ($0,0023), vì context dài hơn (1794–2561 token so với 1000). Tiết kiệm mỗi câu là số âm, nên **không bao giờ hoà vốn** ($0,445 cho wiki, $0,897 cho graph là chi phí chìm). Index chỉ đáng tiền nếu đổi được độ chính xác, mà ở đây nó không đổi được: wiki −14 điểm, graph −2, hybrid ±0.
4. **Kiểm tra tay 5 câu** (đọc câu trả lời và trang gốc):

   | Câu | Judge | Tôi | Ghi chú |
   |---|---|---|---|
   | flat q11 | 0,5 | 0,5 | chọn phía PDFKit, không nêu mâu thuẫn |
   | flat q07 | 0,5 | 0,5 | bảo "không nói về betweenness", nhưng trang có dòng `directed:true` |
   | graph q18 | 0,5 | 0,5 | đúng "major release", thiếu "six months notice" (trang deprecation dòng 27) |
   | wiki q09 | 0 | 0 | trả lời "does not cover" sai |
   | closed_book q19 | **1** | **0,5** | đoán chung chung, bịa `import … from 'graph-nexus'`, thiếu wildcard import / `.d.ts` cũ |

   Đồng ý **4/5**. Thiên lệch quan sát được: judge dễ dãi với câu trả lời *nghe hợp lý* (closed_book được 1,0 ở q10, q14, q19 dù không có ngữ cảnh), và thiên vị câu dài, tự tin. Do judge cùng họ model với generator, có thể có self-preference (Panickssery et al. 2024). Ngược lại, judge chấm nghiêm và nhất quán với câu từ chối sai (0 điểm).
5. **Bootstrap 95% (1000 lần, 25 câu):** hybrid − flat = +0% [0, 0]; agentic − flat = +0% [0, 0]; graph − flat = −2% [−6%, 0]; wiki − flat = −14% [−30%, 0]; flat − closed_book = +54% [+36%, +70%]. Chỉ khoảng cách giữa RAG và closed_book là có ý nghĩa. Mọi chênh lệch giữa các hệ thống RAG đều chạm 0, nên với 25 câu chưa đủ bằng chứng hệ thống nào hơn flat.

**Giới hạn:** 25 câu (conflict chỉ có n=1, aggregation n=2), chạy một lần, judge cùng model với generator (gpt-4.1), giá là bảng giá niêm yết. Mỗi lời gọi đều được cache nên kết quả tái lập được, nhưng không đo được phương sai giữa các lần chạy.

## 8. Khuyến nghị

> *"Với một bộ tài liệu SDK thật của công ty, tôi sẽ bắt đầu bằng **flat RAG (heading chunk + BM25 tách camelCase)**, rồi thêm agentic khi cần."*

Trên corpus này, flat đạt 96% với chi phí $0,0026/câu và không tốn tiền index. Graph và wiki tốn $0,45–0,90 để index nhưng không hơn về accuracy (CI chứa 0), và còn đắt hơn mỗi câu, nên không bao giờ hoà vốn. Điểm yếu thật sự không nằm ở retrieval mà ở **generation trên mâu thuẫn**: q11 có đủ trang gold nhưng mọi hệ thống vẫn chọn một phía. Cách sửa rẻ hơn là thêm bước "kiểm mâu thuẫn" khi context có các trang nói khác nhau, hoặc dùng các dòng `CONFLICT:` của wiki như một công cụ lint tài liệu, thay vì làm nguồn trả lời. Knowledge graph đáng tiền khi tài liệu lớn hơn nhiều, câu hỏi không nêu tên API, hoặc cần câu hỏi bao quát (global summaries). Khi đó cần thêm entity resolution và kiểm tra evidence có *ủng hộ* quan hệ hay không, vì hiện tại các thực thể rác như `require`/`party` đang làm nhiễu seed.
