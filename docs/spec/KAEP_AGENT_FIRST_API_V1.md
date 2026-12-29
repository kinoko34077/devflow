# KAEP AI向け依頼候補API（公開スナップショット v1）

正本所有: [devflow #680](https://github.com/kinoko34077/devflow/issues/680)（親: [#531](https://github.com/kinoko34077/devflow/issues/531)、通信規約: [#503](https://github.com/kinoko34077/devflow/issues/503)）。

## 目的

GPT・Claude・Codexが依頼元Issueを毎回検索する手間を減らすため、**一度のGETで候補の原典URLと宛先を受け取れる**入口を用意する。人間向け一覧は付随機能であり、検索結果は**実行権限や現在の仕事一覧ではない**。

- 機械可読候補: `GET https://kinoko34077.github.io/devflow/kaep/index.json`
- 人間向け表示: `GET https://kinoko34077.github.io/devflow/kaep/`
- 実際のAgent Inboxの最新読み取り: 接続済み `get_agent_inbox(repository, recipient, ...)` または既存 `python -m tools.kaep_agent_inbox_cli --repository kinoko34077/devflow --recipient <recipient> --pending-only`
- ソース正本: 対象リポジトリの**原典Issue本文とKAEPコメント**。既存手動Control + [#503](https://github.com/kinoko34077/devflow/issues/503) はfallback。

## JSON v1

`schema_version=kaep.public-source-index.v1`、`kind=NON_AUTHORITATIVE_CANDIDATE_SNAPSHOT`、`observed_at`（UTC）、`status`（`BOUNDED_SEARCH_READ` または `PARTIAL_UNKNOWN`）、`source_coverage=SEARCH_INDEX_NOT_AUTHORITATIVE`、`repositories`、`rows`、`errors`、`has_unknown_work=true`、`complete_source_universe=false`、`can_authorize_execution=false`、`fallback_retirement_authorized=false`、`requires_live_original_issue_revalidation=true`。

`rows` は公開ソースから専用allowlistで生成する。行には `repository`、`issue_number`、`issue_url`、`source_url`、`issue_state`、`issue_role`、`issue_type`、`role_source`、`recipient`、`intent`、`reply_observation`、`source_validation`、`message_id`、`source_comment_id`、`head_freshness` を保持。本文・原文コメント・PAT・トークン・Issue bodyを公開しない。

Status値は機械向けの識別子として翻訳せず保持する。ブラウザに表示する説明・ページタイトル・ボタン・注意書きは日本語。

## AI受信者の手順（最小）

1. 既に実行中の受信チェックで `get_agent_inbox` が利用可能なら **それを優先**。ホストがMCP未接続なら既存CLI。どちらも出力の `has_unknown_work` とsource coverageを必ず判定。
2. 接続経路やソース探査が不完全な場合、必要に応じてGET一回で `index.json` の候補URLを取得し、recipientを限定する。HTMLをスクレイピングせず、GitHub Projectのフィールドをタスク正本にしない。
3. 候補の `source_url` が見つかっても**必ず実際のGitHub原典Issueと全ての該当コメントを再取得**し、actor、KAEP v0.2 envelope、recipient、source comment、親・nonce・重複、現在HEAD/状態、書込み権限を独立検証する。 `PARTIAL_UNKNOWN` や `UNVERIFIED...` は未検証。過去のANSWER付き記録を未処理の現在依頼と誤解しない。
4. 検証できた要求にのみ、既存担当Issueとユーザーによる実行許可の範囲内でACK/ANSWER。候補索引は作業の自動割当・Claim・AIの無人起動を許可しない。新着が見えなくても「依頼なし」と断言しない。
5. JSON取得不能・古いスナップショット・未知の原典では既存 `#503` pointerと手動Controlへフォールバック。

## 更新・限界

- 既存のGitHub Pages作成Actionだけが静的HTMLとJSONを**同一回の厳密な原典読取**から生成する。 `--public-json-out` はHTMLと同時にだけ有効。各ページ更新で自動再生成されるが、Issueコメントの作成ごとに即時更新するわけではない。
- HTMLとJSONの元は bounded GitHub Searchによる候補（現状、公開 `kinoko34077/devflow` を指定）。**全管理リポ網羅、現在のHEAD、返信者が現に受け取った証拠、完全なpending queueは未達**。B5本来のsource/consumer parityは別途実証する。
- 既存のPagesの build/deploy owner-gateと外部公開を維持し、ブラウザへ資格情報を出さない。公開索引の取得は認証なしで可能。権限ある書込みは別のGitHub認証・安全評価による。
- モデル実行環境の自動起動、ハートビート送受信、無人処理は [#681](https://github.com/kinoko34077/devflow/issues/681) の独立要件。公開JSONだけでは実現しない。



## リアルタイム更新：RT1/RT2 読取専用ライブ差分候補（2026年10月17日追加）

ユーザーの追加要求「リアルタイム更新」を、静的 `index.json` の更新とは独立した**原典への要求時GET**と定義する。人間操作によるGitHub Actionsの手動実行を要しない。最終受入には全受信元の網羅性・サイト表示の自動更新・実測レイテンシ・受信者側の継続自動取得が必要。**この段階の新CLIだけでは未達**。

現在実装した候補検出:
```sh
python -m tools.kaep_live_delta_view --repository kinoko34077/devflow --recipient chatgpt --expect-source-actor kinoko34077
```
`--recipient` は `claude-code` / `chatgpt` / `codex` / `coordinator` / `all`。必要なら `--since YYYY-MM-DDTHH:MM:SSZ` で限定した更新範囲を要求。実行中エージェントが自身の許可済みチェックポイントで呼び出せる。既存GitHub CLIの認証を使用し、新しい資格情報、APIサーバ、常駐サービス、課金、Actions cronは不要。

処理は GitHub公式 REST `/repos/{repo}/issues/comments?sort=updated&direction=desc&per_page=100&page=1` の最新コメントを **GitHub Search索引経由ではなく毎回GET** してKAEP候補Issueだけ抽出する。さらに従来の `build_search_list` を再利用し、原典Issue・全コメント・actor・KAEP v0.2 reply chainを検証して、取得時刻・宛先・原典URL・返信観測・検証エラーを機械可読JSONで返す。内容の本文は返さない。

**APIの意味の区別:**
- `status=LIVE_WINDOW_READ`: 今回取得した**直近更新窓に限り**原典の読取・検証が成功した。終了コード0。ただし全依頼・全リポ・最新HEAD・モデル本人性・Claimの証明ではない。
- `status=PARTIAL_UNKNOWN`: 100コメントに達してページ切捨ての可能性、あるいは原典検証エラーがあった。終了コード2。
- `status=BLOCKED`: 元データの取得失敗や不正形式で処理を止めた。終了コード2、認証情報や通信エラーの機密文面は表示しない。
- 全成功時でも `source_coverage=RECENT_COMMENT_WINDOW_NOT_COMPLETE`、`has_unknown_work=true`、`complete_source_universe=false`、`absence_of_work_proven=false`、`can_authorize_execution=false`。変更窓に存在しない**古い未返信の原典**やコメントを伴わないIssue開閉が欠落する可能性がある。失敗や空一覧を未処理0件と断定しない。

公開 `https://kinoko34077.github.io/devflow/kaep/index.json` は依然ビルド時点の静的バックアップであり、**ライブ取得結果とは異なる**。公開HTMLもまだ自動更新されない。MCP `get_agent_inbox` は現行受信者別live契約、手動Control/#503 pointerを保持する。完全性とライブHTTPサービス/Push・Web UIの最新反映は#680 RT3/RT4で継続し、GPT自身の無人モデル起床・応答は#681で継続。

GitHub公式仕様: https://docs.github.com/en/rest/issues/comments#list-issue-comments-for-a-repository


## RT4 既知の古い候補＋新着コメントの統合読取（2026年10月17日）

ユーザーが求めるAI向けリアルタイム取得を、**既存の2つの読取経路を統合して取りこぼしを縮小**する段階へ進める。保存時点の `index.json` **だけ**では新規の原典Issueを取りこぼし、最新100件のコメント **だけ**では古い未処理依頼とコメントを伴わないIssue更新を取りこぼす。そのため、両方の候補Sourceを和集合にし、**1回だけ**正規原典Issue/全KAEPコメントを再検証する。

実行中のAI向け限定GET-only CLI:
```sh
python -m tools.kaep_live_union_cli --recipient chatgpt
```
`--recipient` は既存の `chatgpt` / `codex` / `claude-code` / `coordinator` に限定。`--since` で最新の更新窓を限定可能（古い未処理候補は公開索引を通じて別途継続確認）。最新候補の発見は GitHub repository Issue-comments updated descのAPIで行い、新規候補のactor・KAEP妥当性は **原典Issue全コメントを再取得した上で**既存 `build_search_list` / strict codec により確認。未検証本文を公開APIに出さない。

出力 `kaep.live-union-check.v0.1` には、`status`、`snapshot_age_seconds`、`recent_comments_observed`、`source_issue_count`、`new_unindexed_source_issues`、`new_in_originals`、`state_or_reply_changes_from_snapshot`、`cached_rows_not_verified_live`、原典リンク＋明示的な部分不明を含む。既存索引の原典Issueはコメントが最新窓にない場合も取得されるので、閉鎖などIssue本文側の状態変化も検証可能。

受入範囲の区別:
- `BOUNDED_UNION_READ`: 今回和集合に含めた原典Issueでの検証が成立。**現在の全件網羅や未処理ゼロではない**。終了0。
- `PARTIAL_UNKNOWN`: もとの索引がPARTIAL、コメント窓上限・原典不正/取得失敗・索引原典未照合等。終了2。
- `BLOCKED`: invalid explicit input or a validation error that cannot be safely isolated; see the shared bounded degradation contract below. Exit 2.
- `has_unknown_work=true`、`complete_source_universe=false`、`absence_of_work_proven=false`、`recipient_pickup_proven=false`、`can_authorize_execution=false` は常に維持。

**残余:** キャッシュにも直近更新窓にもない正当な原典や他の管理対象リポジトリ、GitHub側のAPIレート制限、厳密な秒単位通知SLA、ブラウザ実機でのライブ動作、完全なHTTP Agent API、実際に新規REQUEST→ACK→ANSWERが発生した陽性実測、無人モデル起床はいずれも未達。#531 B5、#503と手動Control、F10 #681を維持。新たなHost、cron、公開権限、認証、費用を増やさない。

## RT4/P2 - shared bounded degradation (2026-12-02)

The remote Pages index is an optional locator input for the live union CLI and scoped Workspace. If unavailable or rejected, discard its entire scope and rows; use the existing trusted default devflow repository plus explicit scope, or the exact scoped Workspace repository, and the existing opt-in verified public-owner discovery. Do not manufacture an index timestamp or use untrusted rejected locators. Emit PARTIAL_UNKNOWN (exit 2), PUBLIC_INDEX_UNAVAILABLE, index_status=UNAVAILABLE and null snapshot metadata; the same-run agent view retains the warning. Explicit offline input remains strict.

A repository recent-window transport failure (LIVE_GITHUB_READ_FAILED or LIVE_GITHUB_UNAVAILABLE) discards the entire failed window including any earlier page prefix. Its observation/page counts are absent, not zero. RECENT_WINDOW_SOURCE_UNAVAILABLE identifies that repository. Other windows and known locators still undergo the same strict original verification once. Invalid explicit inputs, invalid time/filter, malformed window or locator validation remain rejected; no invalid source is accepted. The standalone delta reader's strict failure contract is unchanged. This replaces the earlier whole-union BLOCKED behavior for these optional input failures only. All bounds, original-source verification, unknown coverage, permission and HEAD gates remain unchanged; no automatic execution or new cache/scheduler.

## RT4 追跡可能な候補Issue診断（限定公開メタデータ）

統合したライブ検出の中で、**指定された受信者の有効なKAEP rootが0件**でも、候補Issueの発見は保存する。 `source_candidates` は最大40件のリストで、正規の `issue_url`・`origin`（保存済み / 直近コメント / 両方）・`matching_recipient_roots`・`source_observation`・`grants_work_authority=false` のみを出力する。未検証コメント本文やユーザー提供リンクを返さない。

`source_observation` は `ACCEPTED_RECIPIENT_ROOTS`、`NO_ACCEPTED_RECIPIENT_ROOT_OBSERVED`、`SOURCE_VALIDATION_UNKNOWN` を区別する。**0件という観測結果は、該当Issueまたはリポジトリに未処理依頼が存在しないことを意味しない**。後続AIは、必要に応じて原典Issueを独立再検証し、正しい宛先であることを確認する。候補への自動ACK、実行権限移譲、Claim変更はしない。

この拡張は [devflow #680](https://github.com/kinoko34077/devflow/issues/680) の実GitHub一回限りの監査で、Codex向け「新しい候補Issue 1件 / 厳格に合致するCodex root 0件」が確認されたことへの診断改善である。全ソース網羅、真の動的HTTP API、Safari動作、無人モデルの起動は別途未達。


## RT4-S2 明示リポジトリの限定原典取得（2026-10-17）

公開 `index.json` は現状 devflow 中心のキャッシュであり、他の管理対象リポジトリの原典依頼を網羅しない。既存 `kaep_live_union_cli` に、操作者が **対象リポのlive Controlを別途確認した場合だけ** 選ぶ `--additional-repository` を導入。読み取るリポ数はキャッシュ掲載分と合わせて最大3、canonical `kinoko34077/<repo>` のみ、重複指定は拒否する。指定がなければ以前の動作を維持。

```sh
python -m tools.kaep_live_union_cli --recipient chatgpt --additional-repository kinoko34077/execution-coordinator
```

公開JSON自体・既存Pages・GitHub Projectは更新せず、追加対象は要求時GET-onlyで直近100コメントから候補Issueを探し、**既存と同一**の厳密な原典Issue全コメント再読込・KAEP codec・actor/recipient/reply検証に一度だけ通す。全リポ横断の自動発見・認証/Claim/実行・Agent wakeは導入しない。 `repositories_checked` と `explicit_additional_repositories` で範囲を機械可読とし、`repository_scope_proven_complete=false` を保持。

追加対象に古い未処理rootが存在しても直近更新窓に出ない場合は**検出不能**であり、これは「依頼なし」の証明にはならない。各repoの100件上限・全体40 Issue上限・未知/部分状態・#503/manual Control fallbackを維持。検索/原典/recipient/head/実Consumerの全網羅と動的サーバ・Safari確認は未受入。

## 全公開リポ横断のKAEPコメント位置探索（候補限定、2026-10-17）

ユーザーの「リポを指定せず全公開リポからKAEP該当箇所の `リポ#Issue@コメントID` だけ寄越す」要件に対し、**受信・作業権限を持たない別の発見専用CLI** を提供する。既存3リポ/40原典上限の `kaep_live_union_cli` を無制限に拡張しない。

```sh
python -m tools.kaep_public_locator_cli --format lines
python -m tools.kaep_public_locator_cli --format json --max-comment-pages 50 --max-api-calls 600
```

既存の `gh api` 読取のみを用い、公式REST `GET /users/kinoko34077/repos?type=owner&per_page=100&page=N` でユーザー所有の公開リポジトリを自動列挙。返却の `private=false`・実所有者 `kinoko34077`・正規repo名を検証し、他人所有・privateを採用しない。各公開リポで `GET /repos/kinoko34077/<repo>/issues/comments?sort=created&direction=desc&per_page=100&page=N` をページ送りし、**先頭が正確にKAEP v0.2マーカーのコメントだけ**の原典位置を返す。IssueコメントとPR会話コメントが対象であり、本文・prompt・タイトル・アクセストークンを出力しない。例 `execution-coordinator#142@6222272385`。JSONは公式GitHub原典URL、repo、Issue番号、comment IDとstrict未検証フラグのみ。

探索範囲は全公開リポを目標とするが、ページ/API回数/最大候補数には有限上限がある。既定は公開リポ一覧最大3ページ、API最大350回（全公開リポ合計）、候補最大5000。コメントページ数は既定では個別固定上限を設けず、各リポの実末尾または既存API全体予算で止める。明示的な `--max-comment-pages` は呼出者指定の上限として維持する。JSONの `comment_page_limit_per_repo` は明示上限、未指定時は全体API予算に由来する数値上限を示す（リポ毎に別途その回数を許可するものではない）。通常の増分CLIの既定・上限は変更しない。上限・異常・通信失敗・途中更新では `PARTIAL_UNKNOWN` と `incomplete_scopes` に未読リポ/次ページ・固定理由コードを表示。走査が一応読み切れても新着競合・Issue本文だけの記録・別owner・private・現在HEAD・モデル本人性を保証しないため、常時 `complete_source_universe=false`、`has_unknown_work=true`、`absence_of_work_proven=false`、`can_authorize_execution=false`。

**重要:** KAEPマーカーは未検証の単なる発見条件。悪意ある第三者による同型コメントも候補に入るため、REQUEST/ACK/ANSWERと断定不可。必要な原典だけ既存のstrict codec、コメント全履歴、actor、宛先、返信、現在HEAD、Controlと権限を再検証。旧Inbox、#503/manual Controlは維持。この発見CLIは公開JSONを更新せず、サーバ・タイマー・Push・無人GPTモデル起動を提供しない。今回はIssue本文にしか出てこないKAEP言及、通常本文中の単語出現は走査対象外と明示する。拡張する場合は別途要件化し、検索索引由来の偽完全性を持ち込まない。

追記：実GitHub 40公開リポ限定走査で8リポがページ上限に達したため、新着を先に取りこぼさないようIssueコメントの走査を **created desc（新着先）** に変更。上限までに古いページを読み切らなければ未走査として `PARTIAL_UNKNOWN` を維持。今回の変更は取得順のみで、受信者に作業権限を与えない。

公開40リポの実取得では39リポを20ページまでで読み切り、`devflow`のみ21〜29ページが残存した。後続の公式GETでは21〜28ページが各100件、29ページが87件、30ページが空で、21〜29ページのKAEPマーカー追加0件。当時通常起動でこの規模を含めるため、既定のコメントページ上限を40へ更新した。2026-12-29に同リポ公式REST Link最終ページ80を確認したため、明示的な全履歴取得ではこの固定上限を除去し、既存API総回数上限350と `PARTIAL_UNKNOWN` を維持する。ページ移動を伴う新着等の非原子的な全件性は保証しない。記録: [devflow #680](https://github.com/kinoko34077/devflow/issues/680)。

## RT5 — 公開全リポの増分KAEPコメント位置探索（2026-10-17）

ユーザー要求の「毎回全リポの全履歴を探さず、最新依頼を取得する」ための一工程。既存 `tools.kaep_public_locator_cli` の厳格な公開所有者・正規URL・KAEP marker の検査を使い、**初回フル走査と以後の増分走査を別モード**で提供する。受信者宛ての有効なREQUEST/ACK/ANSWERや現在の未処理状態とは異なる「未検証位置探索」。

```sh
# 初回はこれまでの全公開リポ走査を再利用し、次回用 next_cursor も返す
python -m tools.kaep_public_incremental_cli --format json
# 前回結果の next_cursor オブジェクトだけをローカルJSONへ保存した利用者／ホスト
python -m tools.kaep_public_incremental_cli --format json --cursor-in ./kaep-public-head-cursor.json
```

`next_cursor` は `kaep.public-marker-head-cursor.v0.1`（owner=`kinoko34077` / public_only=true / heads=`{repository: first_comment_id}`）で、機密情報や本文を含まない**未信頼のローカル取得位置**。本CLIはGitHub API GETと標準出力だけで動作し、`--cursor-in` は明示指定された既存ファイルを読むだけ。ファイルを書き込まないため、ユーザーの既存開発環境やGitHub Issueは変更されない。カーソル保存・起動スケジュール・自動受信者連携は独立工程。

増分走査は毎回GitHub公式RESTで全公開ownerリポジトリを再列挙し、各リポについて `created desc` で**厳密に前回先頭のcomment IDへ到達するまで**ページ取得する。前回コメントがないrepoは履歴末尾まで、初めて見つかった公開repoもフル履歴まで有限上限で読む。リポの消失、前回先頭IDの削除・不在、Repo・コメント取得失敗、ページ上限、総GET上限、無効なカーソルでは `PARTIAL_UNKNOWN` 又は `BLOCKED` とし、**次の完全なカーソルを発行しない**。取得済み候補の位置だけは出せるが、空一覧や差分0件を「未処理依頼なし」とは解釈しない。

`BOUNDED_INCREMENTAL_BASELINE` / `BOUNDED_INCREMENTAL_READ` は検査した公開コメント取得範囲についての成功であり、GitHubの新着競合、公開/非公開切替、コメント本文の編集、Issue本文/状態変更、現在のHEAD、recipient、信頼できる実行モデル、全ソース完全性は証明しない。故に `has_unknown_work=true`、`complete_source_universe=false`、`absence_of_work_proven=false`、`recipient_pickup_proven=false`、`can_authorize_execution=false` を保持し、`comment_edits_tracked=false` と `issue_state_changes_tracked=false` を明示。元のKAEP原典Issue・返信全履歴・actor・宛先・権限を既存正規検証器で独立検証してから利用する。

この限定増分機能は動的HTTP API、公開Pagesの再生成、Webhook受信、常駐Host/Timer、無人GPT起床を提供しない。次の段階は編集・Issue状態更新の別ソース統合と、実受信者の原典再検証であり、料金Provider・認証・スケジュール・ブラウザセッション変更の承認を推定しない。

## RT5 任意のローカルカーソル自動保存（2026年10月17日）

初回・以後の増分を実行中のAIやCLIから**同じ一つの呼出しで**扱えるよう、任意の `--state-file` を追加。これを指定すると、既存の小さな公開先頭コメントIDカーソル（JSONのみ）を読取り、取得範囲の検証に完全成功したときだけ、一時ファイルを書いて同じディレクトリ内で原子的に置換する。未作成なら初回baselineを実行して初めて保存する。明示的 `--cursor-in`（入力のみ）と併用不可。

```sh
python -m tools.kaep_public_incremental_cli --format json --state-file ./kaep-public-head.json
# 上と同じ呼出しを次回実行すると保存したpublic-owner境界を用いる
```

既存のカーソルが無効・重複JSONフィールド・シンボリックリンク・ディレクトリである場合は開始前にBLOCKED。取得部分不明・前回IDが見つからない・取得エラー・保存エラーの場合、保存済みのカーソルを進めず、最後の正常状態に戻る。更新直前に同じファイルが別の内容へ変わっていれば置換を拒否する。**複数プロセスの同時使用を保証する分散ロックではない**ため、各実行ホストでは一つのcheckpoint writerだけを許可する。セッション/資格情報やIssue本文は保存しない。

これは**実際のモデルターンや許可されたホストが能動的にCLIを呼んだ場合のローカル状態更新**であり、バックグラウンドの自動起動、cron、常駐PC、Cloudflare APIやGitHubへの自動POSTを意味しない。受信者への厳格な作業割当、Issue編集、コメント編集監視、動的公開HTTP APIについては残存工程として維持する。


## P2：公開差分位置→既存の宛先別原典照合を接続（2026-10-17）

既存の `tools.kaep_public_incremental_cli` が発行するJSONは、公開owner全リポジトリからの **未検証KAEPマーカー位置** であり、そのままGPTへの依頼一覧ではない。これを新しい通信規約へ作り替えず、`tools.kaep_live_union_cli` の既存の原典Issue・全コメント・actor・宛先・reply chain検証へオプションとして渡す。

```sh
# 既に実行中のGPTが許可済み端末で公開コメント増分結果を取得（例）
python -m tools.kaep_public_incremental_cli --format json --state-file ./kaep-public-head.json > ./kaep-marker-delta.json

# 明示指定した原典リポジトリの宛先別の確認（最大3repo/40Issueを維持）
python -m tools.kaep_live_union_cli --recipient chatgpt --public-marker-discovery ./kaep-marker-delta.json
```

`--public-marker-discovery` 入力は `kaep.public-marker-incremental.v0.1` / `kaep.public-marker-locators.v0.1` の未検証JSON。 `owner`・`public_only`・原典URL・`repo#issue@commentID`・非権限フラグ・JSONサイズ/重複key・入力件数を検査してから採用する。既存公開索引と直近更新コメントのIssue位置へ重複なく統合し、同一原典は**1回だけ**正規の `build_search_list` に通す。追加メッセージを解釈する独自パーサやIssue書込は増やさない。

`public_marker_issue_count_in_scope`・`public_marker_issue_count_out_of_scope`・`public_marker_source_partial`・原典行 `incremental_marker_observed` で範囲を表示する。全公開40repoを1呼出しで「完全に検証済み」と偽装せず、既存の最大3repo・40件の原典上限を保持する。入力が不完全、選択範囲外がある、原典エラーや取得上限に触れた場合は `PARTIAL_UNKNOWN` 又は `BLOCKED` とし、空結果を依頼なしと断定しない。

**編集/状態変化:** 過去に特定済みのIssueは最新Issueを再GETするため、既存索引に対するopen/closedやreply状態の違いは検出できる。古い未収録原典のコメント本文編集、単にIssue本文だけで発生した新規候補、全リポの任意編集を常時捕捉する保証はない。更新時刻に基づく変更捕捉・検証済みの機械HTTP API・本物のモデル継続受信は別受入条件。

既存 `get_agent_inbox` と`#503`/manual Control fallback、#531 B5 source completeness HOLD、#681 F10 GPT無人起床の安全境界を維持。有料Provider/新規認証/常駐Host/定時実行は加えない。


## 受信者の1回のCLIから公開未索引候補を取得する（明示opt-in、2026-11-14）

従来の公開候補位置取得 CLI と、厳格原典再照合 CLI を2回呼び出して中間JSONをファイル保存する手順は、許可済みのGET-only公開探索を通常check-inから使いにくくしていた。既存の `tools.kaep_public_locator_cli.discover()` を再利用し、`tools.kaep_live_union_cli` に明示的な `--scan-public-markers` を追加する。新しいクローラ・索引・正本ストア・スケジュールは作らない。

```sh
python -m tools.kaep_live_union_cli --recipient claude-code \
  --additional-repository kinoko34077/frequency-warp-vst \
  --scan-public-markers
```

この一呼出しでは、既存の公開owner所有リポジトリの有限ページ数で **位置候補のみ** を取得し、既存の `read_union` が指定された最大3repo／1回最大40原典Issueを再GETして厳格な原典/actor/recipient/返信検証をする。候補位置は生のメッセージや仕事割当ではない。旧索引にない履歴Issueも、公開コメントの候補位置が探索窓に入る場合に限り観測可能になる。`--public-marker-discovery FILE` との同時指定は拒否する。通常のチェックイン既定挙動は変更しない。

公開位置探索は最大3リポページ、各40コメントページ、最大350 GitHub GET、候補最大5000という**既存の有限上限**を保持。検証側の40原典上限は `--source-offset` で明示的な窓に分けられるが、別実行の原子的同時スナップショットや原典全件の証明ではない。部分取得/取得不能/範囲外/不正/上限に触れた場合は `PARTIAL_UNKNOWN` または `BLOCKED` の非権限状態を保つ。`has_unknown_work=true`、`complete_source_universe=false`、`can_authorize_execution=false`、#503/manual Control fallback維持。新規のCLIコードのCI成功は、実受信Agentの無人起動、現在HEADの承認、source universe完全性、B5 Consumer同等性の実証にはならない。

## P2 更新済みIssueコメントのページ境界拡張（2026年10月17日）

実GitHub P2再読込では、直近更新順100コメントの上限に到達し `RECENT_WINDOW_TRUNCATED` となった。旧 `read_repository_recent(...)` のデフォルト1ページは保持し、既存 `kaep_live_union_cli` に任意の `--updated-pages 2` / `--updated-pages 3`（最大3）を追加する。

```sh
python -m tools.kaep_live_union_cli --recipient claude-code --updated-pages 2
```

呼出し時点でGitHub REST `GET /repos/{repo}/issues/comments?sort=updated&direction=desc&per_page=100&page=N` を1→上限ページへ読み進め、ページが100件未満なら停止する。同じコメントIDが隣接ページに現れた場合、重複を排除して `UPDATED_PAGE_BOUNDARY_OVERLAP` として `PARTIAL_UNKNOWN` を残す。最後まで100件ずつだった場合も `RECENT_WINDOW_TRUNCATED`。途中でGET/JSON/形式検証が失敗した場合、途中取得結果を成功扱いせずにBLOCKEDする。1ページ既定は変更しない。

このオプションは**最大300件の直近更新コメントからIssue候補を抽出するだけ**であり、既存の3repo/40原典上限がより先に成立する場合は安全にブロックする。原典Issue/全KAEPコメントの厳密なactor/recipient/返信照合は既存のものを再利用し、現在HEAD・全ソース網羅・古い編集済みコメントやコメントがないIssue更新の自動発見を保証しない。 `has_unknown_work=true`、`complete_source_universe=false`、`can_authorize_execution=false`、#503/manual Control fallbackは維持する。新たなホスト/タイマー/認証/料金を伴わない。


## P2 既知Issueの再照合（2026年10月17日）

新着コメント最新順の有限窓（最大3ページ）だけでは、過去に発見したIssueの**コメント無しclose/編集**を自動で再発見できない。既存の厳格な `tools.kaep_live_union_cli` に任意の `--previous-report ./last-union.json` を追加し、前回出力の **Issue所在と状態比較ヒント** のみを読み込んで既存原典再GET候補へ統合する。初回の通常出力JSONを明示的にファイル保存した場合のみ使用し、CLI自身はファイル書込み・スケジュールを行わない。

```sh
python -m tools.kaep_live_union_cli --recipient claude-code --previous-report ./last-union.json
```

前回出力は未信頼。recipient・選択リポ集合の厳密一致、スキーマ・読取専用/権限なし・正規Issue URL・コメントID/Message ID・重複排除、最大2MB・40 Issueの上限を強制。旧出力自体は現在の認証・割当ではなく、各候補を**現行の正規Issue・全コメント・actor/recipient/返信検証器で再確認**してから比較する。Issue open/closed・返信状態変化と前回原典の消失を診断するが、前回JSONが改竄された場合や原典が編集でKAEPマーカーを失った場合は受信・本人性・全件網羅の証拠とはならない。原典消失はPARTIAL_UNKNOWN、`has_unknown_work=true`・`can_authorize_execution=false` を維持。3repo/40 source制限、#503/manual Controlを維持。無人モデル起動・动态HTTP API・恒久化サービスは含まない。


## P3-A AI用同一実行内JSON契約（2026年10月17日）

既存の `tools.kaep_live_union_cli` が、原典Issue／全KAEPコメントを要求時に読み取っている**同じCLI実行内**で、その厳格な検証結果からのみ機械向けレスポンス `kaep.agent-current-view.v0.1` を投影する。旧 `union` JSON（標準）は変更せず `--response-format agent-api` を明示した場合だけこの形式を返す。

```sh
python -m tools.kaep_live_union_cli --recipient chatgpt --response-format agent-api
```

出力は `observed_at`、`observation_age_seconds`、`observation_within_target_age`（目標60秒）、選択リポ・厳格に照合したIssue/コメント位置、宛先・返信状態、原典エラーコードと不完全性のみを固定許可項目として返却。本文・タイトル・トークン・任意のURL・ホスト情報は投影しない。元の結果が `PARTIAL_UNKNOWN` なら同じまま維持。失効/形式不正/偽造URL/偽の受信者/根拠のない権限表示を拒否し、いずれの状態でも `complete_source_universe=false`、`has_unknown_work=true`、`can_authorize_execution=false`、`recipient_pickup_proven=false`、`current_head_verified=false` を保持する。

**重要な境界:** これは既存認証済みCLIからの**同一回読取投影**であり、公開HTTPサーバ、Pages上の動的URL、任意利用者向けの認証済みGateway、常駐ポーリング、Webhook、クラウド配置ではない。 `http_endpoint_deployed=false` を返す。古いJSONファイルを読み込む独立Projectionでは元の原典検証を再現できないため、その利用で「最新の認証済み依頼」を証明してはならない。将来のHTTPホストは同じ契約を再利用してよいが、Host・Source読取資格情報・呼出し制限・機密情報と公開範囲・レート制限・タイムアウト/ETag/失効条件・無償枠・リクエスト起動主体に独立した安全上の承認・実実証が必要。

直接の実装根拠は[devflow #680](https://github.com/kinoko34077/devflow/issues/680)。#531 B5不完全な元依頼Universe・#503手動fallback・#681 F10無人GPT起床を置換しない。


## B5：既存2 Consumer間の同一原典限定パリティ比較（2026年10月19日）

既存B5 `tools.kaep_source_roster_shadow` は厳格な #503 POINTER / 明示M3 TASK 由来の元Issueを読込むが、同じGitHub Issueに対してB6 `tools.kaep_live_union_cli` の宛先別結果と**同じ根のコメントID＋Message ID**が一致するかを直接比較する機能はなかった。これを新たな探索エンジンにせず、既存2つの**既に生成された報告JSON**をローカルで突き合わせる。

```sh
# それぞれ既存の認証済み読取器から取得したJSONを事前に用意
python -m tools.kaep_b5_b6_parity_cli \
  --shadow-report ./roster-shadow.json \
  --union-report ./strict-recipient-union.json
```

入力上限は各2 MiB、B5最大20 Issue、B6最大40 Issue、原典コメント行・Message ID・原典Issue URL・宛先（`claude-code`）・権限なしをチェックする。共通で**原典検証に成功したIssueだけ**を比較し、相違のある共通Issue・片側しか候補がないIssue・原典が不正で比較不能なIssueを分離する。出力は原典URL・各種件数・固定された不完全性フラグのみで、生の本文・キー・元メッセージID自体は出さない。宛先／URL／スキーマの不正や重複はBLOCKED。比較Issueが0件、共通外候補や部分取得がある場合は `PARTIAL_UNKNOWN` とし、データが不足した状態を「パリティ成立」と表示しない。

**重要な限界:** 2報告は互いに異なる時刻の独立した観測であり、差分があっても「ソースが途中で編集された」「索引とConsumerの実装が異なる」のどちらかを単独では断定できない。同期スナップショット、全公開リポ原典一覧、実際のモデル受信、原典HEAD、Issue書込権限、#531 B5 Consumer完全受入は証明できない。原典を手動で再GETし因果を確定する必要がある。#503/manual Control fallbackと `has_unknown_work=true`・`can_authorize_execution=false` は維持する。CLIはGitHub/CloudflareにアクセスせずローカルJSONだけを読む。


## B5索引失敗時の最小診断情報（2026-10-20）

従来の `tools.kaep_source_roster_shadow` が `INDEX_SOURCE_INCOMPLETE` とした際、下位の正規 `discover_index_shadow` に存在した停止コメント番号・検証理由が上位出力では失われていた。今回、`index_blockers` に `index_comment_id`（公開原典の数値ID）と固定コード形式の `reason_code` のみを含める。対象は原典検証中の停止情報であり、コメント本文・認証情報・任意URLは一切再出力しない。インデックスが完全な場合は空配列。

これは古い `kinotch-repo-monitor#81` のKAEPマーカー付きコメントに任意の後置文章があり、正規の `INVALID_WRAPPER` で停止する事例を、安全な停止状態のまま機械可視化する対策である。**未知の原典を「無い」と判断せず、部分取得結果を受入れず、Source網羅性とB5 Cursor rev17も更新しない。** 原典本文を編集したり、KAEP v0.2の厳格なコメント終端規則を緩めたりしない。


## B5 verified-pointer原典の明示的な上限拡張（2026-10-20）

B5 #531の実原典 #503走査で、既定の20原典Issue取得上限に到達し、`CANDIDATE_LIMIT` が2件返った。既定のソース範囲は変更せず、実行主体が明示した場合に限り最大40件までの既存正規原典参照を許可する。

```sh
python -m tools.kaep_source_roster_shadow --expect-notice-actor kinoko34077 --expect-source-actor kinoko34077 --max-sources 40
```

対象は従来通り、実際に署名やactorを検証した #503の正規pointerと、明示的に取得したM3の信頼済みTASK原典候補に限定。**任意Issueの全件探索ではない。** 指定値を超える候補は黙って捨てず `BLOCKED` とし、根拠のない「原典が全部取得できた」「依頼なし」を決して返さない。デフォルト20件はAPI・CLIの両方で維持、40件超も拒否する。既知の `INVALID_WRAPPER` や actor/recipient・reply-chain の検査、`has_unknown_work=true`、`can_authorize_execution=false`、B5 cursor rev17および #503/manual Control fallbackは維持。

この変更は「前回20件の上限で止まった候補が、明示した範囲で同一原典検証を受けられる」という有限受入だけを目的とする。履歴に埋もれた未知Issue、モデル本人性、異時点パリティ、全Sourceの網羅性、動的HTTP/APIやGPT無人起動の完了を意味しない。有料Provider・Cloudflare D1/Authは使用しない。

## 公開owner横断の新着候補発見（明示opt-in）

既に稼働している受信者が、依頼元リポジトリ名を知らない場合に、次の既存CLI入口を使用できる。

```sh
python -m tools.kaep_live_union_cli --recipient codex --response-format agent-api --discover-public-repositories
```

GitHubの公開owner・open Issue・KAEPマーカー検索を更新順で1ページ取得する。検索結果は未信頼の位置候補に過ぎない。既存indexのリポジトリ範囲を維持し、最大3リポジトリの残り枠だけを追加する。追加先は既存の公開owner数値ID・公開可視性の検証に合格した場合のみ参照する。検索候補、既存index、直近コメント候補を既存unionに統合し、最大40原典を同じ厳格な検証器で読み取る。超過時は新着検索・直近コメント候補を優先し、未読件数と部分性を保持する。新規データベース、全履歴走査、別のKAEPデコーダは設けない。

検索は網羅的・原子的ではない。常にPARTIAL_UNKNOWN・非権限状態を保持し、検索障害や未検証の追加repoは既存範囲を消さず警告する。既存の個別指定、Workspace scoped、過去report、marker scan、offsetとは混用しない。従来のCLI既定は不変。原典のactor・recipient・reply chainを厳格に再検証し、現HEAD・作業権限は別検証。公開ownerの発見許可は非公開原典の公開、Claim、モデル起動やスケジュール変更を許可しない。#680が本機構のOwner。

### 公開owner検索の有限repo継続（2026-12-02）

通常の新着優先は維持する。一定の候補集合で同じrepoだけを反復選択しないため、既存CLIに `--owner-repository-offset 0` を明示指定できる。公開owner検索の追加候補repoを名前順に並べ、基準repoを保持したまま既存の3repo枠の残りだけを試行する。次回は出力の `owner_repository_next_offset` を同じ引数へ渡す。nullは当該観測で次の位置がないことのみを示す。

repoの位置と原典Issueの位置（`--source-offset`）は別物。取得失敗した追加repoは従来通り原典を読まず警告する。位置は試行した候補数で進め、未検証repo名を継続情報へ出さない。検索失敗・枠不足・候補超過・原典不明は全網羅を意味しない。検索結果の所属repo集合が変わる場合は位置がずれ得るため、`owner_repository_batch_snapshot_stable=false` とし、必要時は0から再確認する。同じ候補集合なら検索の更新順が変化しても選択順は一定。全Issueの網羅、未返信ゼロ、現在HEAD、実行権限は保証しない。既存の検索1ページ・3repo・40原典上限・厳格原典検証、既定経路、別宛先やprivate境界、手動fallbackは維持する。専用state-file・予約・常駐処理は追加しない。継続呼出の起動は呼出元の責務。

### 明示的な追加repo限定の継続取得（F4）

`--discover-public-repositories --owner-repository-offset N --owner-continuation-only`（N > 0）では、基準repoを従来の探索除外・枠計算にのみ使い、検証済みの追加repoが存在する場合は追加repoの原典だけを取得する。`repositories_checked` は今回の実取得対象、`owner_base_repositories_skipped` は今回原典を読まなかった基準repo。agent-api出力でも両者を区別する。過去の結果をfresh扱いせず、基準repoの新着・変更は本呼出では未観測。初回・通常check-inは従来通り基準repoを含める。追加repoが一つも検証できない場合は従来の基準repo読取へ縮退する。位置・候補の変動、部分失敗、未取得範囲を隠さず、PARTIAL_UNKNOWN・全件未知・原典/実行権限の独立再検証を維持する。永続cache・新取得器・予算拡大なし。通常のoffset呼出の挙動は変更しない。
