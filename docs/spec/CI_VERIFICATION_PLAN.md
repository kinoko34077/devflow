# CI共通検証判定 — R1初期契約

Owner: [devflow #1121](https://github.com/kinoko34077/devflow/issues/1121)。状態: R1初期実装候補。CI省略の実運用は未接続。上位規則は [運用Manual §5.2/6](../operations/AGENT_OPERATING_MANUAL.md) 。本書は共通判定の技術契約のみを所有する。

## 責務
必要な保証と、現在有効な同等証拠の差だけを追加検証する。MCP・CLI・Workflowは同じ `tools.ci_verification_plan.assess_verification` を参照する構造とし、別実装しない。今回は純粋判定を先行。既存のReview、Goal Plan、metadata validator、GitHub取得、release gateは各ownerのまま。信頼済み取得・要求生成・実行への接続はR2/R3。自己申告の証拠は採用しない。

## 入出力
- Requirement = repository + guarantee + identity（保証を変える全入力の識別値）。identityは保証ごとにownerが定義し、完全性をcollector/adapterが保証。固定次元数・全repo共通の環境値を要求しない。codeなら実候補tree、検証定義、環境、依存等。metadataなら対象本文・validator等。外部状態なら対象・鮮度。意味のある変更だけが再検証を要する。
- Observation = 同じRequirement、現在の試行のoutcome、原典参照、証拠期限（時刻で失効しない場合のみNone）。認証・対象/実tree・実ジョブ・試行・鮮度の確定はcollector責務。古い失敗とその後の成功を同時にcurrentとして渡さない。不完全な取得から完全な証拠集合を捏造しない。
- Decision = action、reason、必要時証拠参照。純粋判定、書込/ネットワーク/保存/認証なし。

| 結果 | 意味 |
|---|---|
| HOLD | 要求の同定/判定時刻が不明。当該保証を省略せず、回復・代替を検討 |
| WAIT | 現在の同等試行がqueued/in_progress。二重起動回避候補。成功ではない |
| RUN | 有効同等証拠なし、または現在の証拠が非成功・矛盾・参照欠落 |
| REUSE_CANDIDATE | 全入力同等、現在の成功証拠あり、期限内。承認済みconsumerで適用可否を別確認 |

異なるrepo/保証/identityは流用しない。期限切れと時刻不明の証拠は使わない。現行の同等試行が進行中なら完了を観測し再判定。進行中を成功扱いしない。現在の失敗/取消/skipped/未知を成功として扱わない。新しい実base・統合候補・テスト・環境・依存が変化した場合は該当保証を再検証。native必須checkの失敗、正式Review、実環境/公開/不可逆操作、安全・権限条件はこの判定で解除できない。判定器だけでは証拠の真正性やidentity完全性を証明できない。

## 初回検証と非目標
`tests/test_ci_verification_plan.py` の代表同等tree・metadata独立・全入力差異・別repo/保証・非成功・進行中・矛盾・期限境界・欠落。GitHubのRequired workflowと既存MCP gateは変更しない。効果計測はR4で実際のjob起動数、runner job秒、判定overheadを比較する。今回は追加DB・認証・API・固定tool数・互換移行・個別repo適用なし。

## GitHub原典の初期取得（R1）
`tools.ci_github_evidence` は既存 `GitHubReader` に追加した固定GET入口を利用し、別認証・transport・汎用mapperを作らない。任意URLを受け取らない。#1144の共通マッパーは別owner。現行MCP/CLI公開入口とrelease gateは未変更。

- `read_pr_verification(reader, repository, number)`：PR原典の番号・repo・head/baseを照合し、現行PR本文を既存owner metadata validatorで直接再判定（低コストなので過去のmetadata成功をキャッシュしない）。本文等の入力digestを表示する。openのsynthetic mergeはcommitとbase/headの両親を確認し、実target branchのheadを既存GitHubReaderで追加照合する。PR snapshotとmerge refが共に旧baseでも `CANDIDATE_BASE_STALE`、取得不能・branch同定不成立は `LIVE_BASE_HEAD_UNAVAILABLE` としてcandidate UNKNOWN（metadata結果は保持）。観測時点のbase SHAを返すが原子的保証ではない。mergedの実commitは歴史証拠なので現在branchとの一致を要求しない。候補取得不能でもmetadata結果を保持する。現在の候補treeは**テスト済みtreeではない**。
- `read_run_verification(reader, repository, run_id)`：native runのrepo/workflow/attempt/head/eventとlatest jobsを取得し、runを再読して変化を検出。jobのrun/attempt/head/idを照合。過去attemptのjobはlatest一覧に実在する場合に限り観測対象とする。異なるjob IDを持つ同名matrixを拒否しない。単一ページの不足・欠落・不正はPARTIALであり、完全な集合を推測しない。
- native結果には共通コアを使うが保証は**当該run/jobの結果**に限る。REUSE_CANDIDATEは当該原典結果の再利用候補であって、別候補のテスト省略ではない。PR runのhead_sha/head_commitはhead branchで、実checkout・統合treeとは限らない（実PR #1143 run45507523861のpull_requestsは空）。mainでも任意workflowが実際にcheckoutした対象はrun情報だけでは証明できない。tested_treeはnull、code_equivalenceはUNKNOWNのまま。既存失敗/Review/native gateを解除しない。
- 観測は原子的でない。実行直前には必要なsource revalidationを行う。R1残存/R3で信頼できる実checkout・検証定義・実解決依存・環境の証拠を最小限記録する契約を実証する。高価なログ走査や無条件再実行を前提にしない。native run/job観測と実コード保証の意味を混同しない。


## 既存read-only CLI / MCP接続（R2先行・native観測限定）

既存の `python -m tools.devflow_read_cli` に `ci-pr-evidence --repository OWNER/REPO --pr-number N` と `ci-run-evidence --repository OWNER/REPO --run-id N` を追加する。既存認証・reader・R1原典観測を直接利用し、他操作の引数や混合targetを拒否。新しいアクセス権、ログ/PR本文の出力、任意receipt・host policyの入力、取得器の複製は行わない。

JSONは現行のPR metadata/candidateまたはrun/jobの観測に限定し、can_authorize_execution=false・can_skip_verification=false・requires_source_revalidation=true。終了値0はOBSERVEDの意味のみ（失敗したrunも観測可能、候補tree未確認も区別）。UNKNOWN/PARTIAL/引数不正は2。native REUSE_CANDIDATEは当該run/job結果の観測でありテスト済みtree・別保証・統合可否を証明しない。一般CI等価性・真正receipt接続・既存workflow変更は未受入のまま。MCPの `get_ci_pr_evidence(repository, pr_number)` / `get_ci_run_evidence(repository, run_id)` は、既存CLIと同じ `read_native_ci_observation` に委譲するread-only入口。正の厳密整数と明示repositoryのみを受け付け、既存reader・観測範囲・非権限flagsを共有する。実機でのcatalog更新と真正receiptは別受入。


## 実行証拠の結合（R1）

`read_execution_verification` は既存native run/job観測を利用する内部入口。特定のコード実行保証に限り、`ExecutionInputs` で実checkoutのtree SHA、検証定義、実解決環境、実解決依存、適用policyの各SHA-256を比較する。metadata等の別保証にこの次元を強制しない。ハッシュ対象と正規化は保証ownerの信頼済み収集契約が定める（この入口はハッシュから実行内容を推定しない）。

- `TrustedExecutionReceipt` は保護された収集側が実際のテスト対象・入力・実行時環境と証拠鮮度を計測・認証して渡す内部型。型や自己申告のhash自体は真正性を証明しない。未信頼PRコードが生成したartifact・stdout・任意JSONをreceiptとして採用しない。公開CLI/MCP受付・真正receipt生成・永続化はこの段階では未接続。
- repo/guarantee、run ID・workflow ID/path/event/head、最新job一覧上のjob ID/name/attemptを照合する。jobの実checkout SHAは既存GitHubReaderのcommit GETでtreeを再確認。PR event headのtreeをtested_treeへ転記しない。欠落・不一致・不正・部分観測はUNKNOWN/HOLDで当該保証の省略不可。
- 正常結合後のみtested_treeを返し、既存 `assess_verification` で要求の全入力と観測・現在結果・期限を比較する。現行workflow/jobの非成功は成功証拠にならず、期限切れやidentity差はRUN。REUSE_CANDIDATEは既存gateの解除ではない。原典再検証が必要。
- 保護collector側の実ファイル測定素材として `measure_execution_input_files` を内部追加する。独立確認済みtree SHAと、ownerが必要入力を完全に選んだ4 group（recipe/environment/dependencies/policy）の論理名→canonical絶対regular fileを受け、実bytes SHA-256・size・modeを論理名順で正規化し各group digestに結合する。物理pathはidentityに含めない。欠落・空group・redirect・非regular file・検知された測定中変化は拒否。既存の `ExecutionInputs` を返すだけで、依存探索・環境の完全性・実checkout証明・隔離・真正receipt発行/認証・CI省略は別。入力pathは保護ownerだけが選択し、候補コード/CLI/MCP入力から受け付けない。配布marker互換の `release_tree_digest` は変更しない。
- 本段階のfixtureは信頼済み収集側を模擬し、結合と同等判定のみ実証する。実GitHub runに真正receiptがない場合は従来通りtested_tree未知。次に保護された実行主体による測定・証拠配送・認証の実証を行う。既存MCP専用release gate、CI実行、権限、公開、保存、consumerは変更しない。


## 固定供給候補のnative証拠（R1・Base #66接続）

初回の承認済み固定版供給に一般的なコード等価性・全consumer展開を前提としない。保護されたpolicy側で選択済みの固定repo/ID、channel、policy revision、commit、branch、workflow ID/path、必須job名を `FixedSourceRequirement` に渡す。既存 `GitHubReader` のexact workflow push照会と共通run/job観測を使用し、対象runの一意性、repo/head repo ID、head/branch/workflow/event、成功・必須jobの一意な成功、commit treeを確認する。一意性・identityを確認済みの一覧recordを初回観測として再利用し、latest jobs取得後のexact run GETによる再照合を保持する。成功経路のnative GETは5→4（通常の個別run観測は従来の3 GET）。

`NATIVE_SOURCE_CANDIDATE` は指定固定版のnative成功と供給元treeの観測結果だけを表す。実行済みtreeは推定せず `tested_tree=null`、`can_authorize_execution=false`。取得不能・曖昧・drift・欠落はUNKNOWN、非成功はNOT_SUCCESSFUL。正規policyの真正性、pin/チャネル採否、host保護、供給物検証、実行許可・offline承認は別責務。公開JSON/MCP/CLIからpolicyを受け取らない。既存専用MCP release managerの実運用gateは変更しない。初回供給後の自動候補選択や実行証拠の測定/認証は別受入。


## 保護host固定承認resolver（R1・非稼働候補）

`tools/reference_host_policy.py` は既存 `FixedSourceRequirement` / `read_fixed_source_verification` と Base #76/#77 の `ResolveApproved(repository,channel,policyRevision,pin)` を接続する一つのhost専用入口。別のCI判定・Git供給・cache・公開MCPは追加しない。

- 保護host ownerが承認したUTF-8 TOMLの**実bytes SHA-256**をpolicy revisionとする。host側が絶対pathと期待digestを固定する。requestのrevisionはそのdigestと一致する必要がある。policyの採否・実行主体・path・digest・resolver実装をconsumerに選ばせない。
- `schema_version=1`、`[[sources]]` の各項目は repository、repository_id、channel、commit、tree_sha、branch、workflow_id、workflow_path、required_jobs。repo/channelごとに固定承認版一つ。pin省略はpolicyの固定版、明示pinは完全一致だけ。policyの未知項目・重複・不正・digest不一致・対象外をGET前に拒否。64KiBは設定読み取り時の資源上限であってsource件数の固定ではない。
- native evidenceは毎回既存入口で確認し、policyのtreeと照合する。成功時のみ `RESOLVED` と既存Base resolverの repository/repository_id/channel/policy_revision/commit/mode=CURRENT を返す。source_ref/tree_shaは診断素材、実行済みtreeではない。失敗は非zero終了かつmodeなし。OFFLINEへの自動降格、未承認版の探索・承認・昇格はしない。
- 保護済みprofileから、固定されたPython 3.11以上・絶対script pathを `-I -B` で呼ぶ。host設定の `--host-policy` と `--approved-digest` はconsumer requestの値で上書きしない。残り `--repository --channel --policy-revision --pin` のみ既存resolver引数。JSON/終了値はこの保護された呼出経路内で確認し、任意の外部JSON/stdoutを真正承認として採用しない。引数でdigestを指定できること自体は真正性・権限の証明ではない。
- 初回の明示固定版承認を一般CI等価性の完成まで遅延させない。将来の承認済み自動選択policyは別途受入する。既存保護manager・profile/credential/ACL・consumer・workflow・CI省略は未変更。試験policyは本番承認ではなく、実運用に用いるpolicy、信頼anchor、host配置/実行主体の保護、失効・差替え管理は独立Reviewと必要Human gateの対象。

## 共通hostの配置準備（B1/B3/B4・source候補）

`tools/reference_host_stage.py` は #66 の既存profile固定layoutへ、既に保護側がadmitした `base-source` と `devflow-source`、固定policy実bytes/期待digest、絶対Git/Python、任意の承認済みVerify実bytesを配置する共通組立処理。CI/Bootstrapがそれぞれ手書きで同じprofile/configを組み立てない。repo取得・版承認・policy選択・ACL・認証は追加しない。consumer/Issue入力から呼ばない。

- 既存profile素材を固定pathからexact bytesで使用し、既存resolver・CLIが存在することを確認。新規の独立host root内だけに固定4素材を排他的作成、profileを最後に置く。既存素材があれば上書きせず拒否。途中失敗時は今回作成物のみ消去。rootの保護・checkoutの真正性は呼出元の前提であり、path照合から推定しない。
- Verify未提供時は通常hostのみ（既存Seed側が正式Verify欠落を拒否）。古いVerifyを再利用しない。BootstrapとCIの信頼済み構成側から同じstageを利用し、既存書込資格情報をhost子プロセスへ渡さない。
- 実行入口は信頼済み絶対scriptを Python `-I -B` で呼び、`--host-root --git-executable --python-executable --channel --approved-policy --approved-digest [--trusted-verify]` を保護側固定値で与える。実運用の正規caller、承認済み版の取得/保護、正式Verifyのrequired context維持、実機受入は別。staging成功はadmission/真正CI receipt/本番稼働を意味しない。

## 初回固定版のnative Verify接続候補（B3/R3）

既存 `templates/bootstrap/verify.yml` の native `verify` job・main push/PR trigger・diff check・contents:readを保持し、`render_reference_verify_caller` が承認済みdevflowの完全SHAを指定したcomposite action 1stepを追加する。通常のminimal/legacy callerは変更しない。既存source/workerの実装を再利用し、追加runner・別判定器・既存保護contextの変更なし。既存stage CLIの `--verify-source-sha` は保護側が供給する値で、`--trusted-verify` と排他的。

`actions/reference-verify` はGitHubのimmutable remote action packageを信頼根として、既存resolverで同一policy内の `host-entry-v1`（実行入口）を `stable-v1`（供給Base版）とは独立に解決し、native Gitでexact host commit/treeを確認する。既存stage・profile・CLI verificationへ委譲。consumerがpolicy/host repo/refを選ばない。配布policyは本人承認済みの固定 `stable-v1`（供給版）と、2026-12-03に本人が明示承認した固定 `host-entry-v1`（実行元）を独立に保持する。後者はBase #86のmain受入・native push 3環境成功を確認済み。各entryの正本は配布policyであり、未承認channel/pin・digest不一致・native証拠欠落・tree不一致は従来どおりfail closed。固定版の登録は実caller配線・真正receipt・本番host保護の受入を意味しない。

2026-12-06 JST、利用者の明示承認により初回の中央native callerを `native-verify-v1` として既存配布policyに登録する。承認元は [#1121](https://github.com/kinoko34077/devflow/issues/1121#issuecomment-7444293770) 、固定版は `ec2093eb280694b54ae7d1a70ce77ca391d833e2`（#1329、post-main 47560329083成功）である。既存Base二entryの内容は不変。登録済みcallerの不変package内policyは旧digestのまま利用する。保護済みhostのstage CLI `--admitted-native-verify` は同じ固定承認resolverでdevflowの登録版と現行native証拠を確認してから既存Verify生成器を呼ぶ。未承認・不明・tree不一致は配置前に拒否し、consumer/requestから版を選ばせない。実運用Bootstrap構成・実consumer接続は独立受入であり、ここでは有効化しない。

この初回sourceは固定版の限定運用用で、既存実caller/production workflowは未変更。SHA pinは初回の不変供給を実証するためで、通常の中央更新に各consumer caller変更を要求する方式を恒久化しない。保護済み互換channelの実際の参照解決・失効/復旧は別受入。GitHub hosted Linux/pwsh、Windows/pwsh・Windows PowerShell 5.1の非privileged検証に限定し、Project実行と同じOS userの隔離だけでは真正receipt/host改変防止を証明しない。実native check/必要隔離の受入前に既存required gateの置換・CI省略・本番seed供給を行わない。

固定remote action package内の共通Python package供給：`tools/reference_verify_native.py` が配置する `host/devflow-source` を、最終のBase verificationプロセスとその子プロセスの `PYTHONPATH` に設定する。呼出元の検索パスは継承せず、bytecode生成を抑止する。共通packageの欠落は実行前に拒否する。取得・版選択・承認resolverは追加せず、同じimmutable action SHAのpackageを利用する。信頼側resolver/stagingは従来の隔離Python呼出のまま。consumerのimport経路を保護済みreceiptやコード実行権限の証明として扱わない。実schedulerの供給・個別consumerのテスト収集設定・本番採用は別受入。

既存native Verifyを保持する移行期（Windowsを含む）では同じ固定remote actionの `mode: package-path` が、runnerが既に取得した共通packageの絶対rootを `pythonpath` outputで返す。追加checkout/API・Base版解決・認証・job全体の環境変更・テスト実行・CI判定は行わない。未知mode、不変SHA以外、必要package欠落は拒否する。既存callerは検証stepの `PYTHONPATH` にoutput、`PYTHONDONTWRITEBYTECODE=1` を設定するだけで、固有テスト・OS/matrix・required context・legacy Baseを維持する。既定の `verify` は同じ中央native hostを明示OS/engine（既定pwsh）で実行する。Windows PowerShell 5.1のBase構造化inline引数の既知制限はBase #89で別管理する。これは固定action供給の参照入口であり、独立したnative source admission・強隔離・真正receipt・PC実運用の承認を意味しない。

中央Verifyの実行Action素材 `actions/reference-verify/**` と生成元 `templates/bootstrap/verify.yml` は既存Required main pushの対象とする。中央素材だけを更新しても固定版のnative証拠が欠落しないための入力範囲であり、別workflow/job・イベント種別・権限・実行許可を追加しない。既存consumerの保護workflowは変更しない。


## Native candidate checkout の限定観測（R3先行）

#1364で導入した既存Requiredのevent SHA明示checkoutとnative成功stepを、`read_native_candidate_evidence` が既存GitHubReader・native run/job観測・比較器で取得する。信頼されたpolicy ownerが選んだ同一repository ID、base branch、workflow ID/path/blob、確認step prefixと必要job/step集合を受ける。現在のopen PR・live base・実合成候補の親を照合し、同一repo/head/refの完全なrun一覧で最新runを選択。欠落・非成功・実行中・曖昧・異なる候補/recipeを成功扱いしない。旧成功への無条件fallbackなし。

GitHub native step名に記録したcheckout SHAは、レビュー済みrecipeが実HEADを確認し必要stepを後続実行することを前提に、現在の候補tree/recipeと比較する。異なるcheckout SHAは親とtreeを別途確認する。PR associationが空の場合も同一repo/ref・現在base/headの親を確認し、矛盾する関連情報は拒否する。これは過去のnative候補checkの限定観測であり、真正な実行receipt・環境/依存・鮮度・policyの承認・一般code等価性の証明ではない。 `tested_tree=null`、`code_equivalence=UNKNOWN`、`can_skip_verification=false`、原典再検証必要。新しい権限、MCP公開入口、CI省略、必須check切替は本単位で行わない。


## Metadata-only edit のnative admission（先行source）

`assess_metadata_edit_admission` は一般CI省略ではなく、本文/titleだけを編集した現行PRで、既存native verify保証の対象が変わっていないことを確認する限定consumer候補。保護ownerの選択済みrecipeとnative eventから、同一repo・base/head/ref・実合成候補・最新run/step/recipe・現行owner metadataを既存取得器で照合する。確認後にlive候補/metadataと最新runを再読する。非原子的観測であり、既存native verifyと独立metadata checkの必須性は保持する。

KEEP_NATIVE_CHECKは既存code checkを保持できる候補であって、code checkの生成・新実行の等価性・merge/skip権限ではない。未完runはWAIT_NATIVE（軽量再観測）、候補変更・失敗・欠落はREQUIRE_NATIVE_RECHECK（通常のopened/synchronize/reopenedによる現候補CI）、不明/矛盾はHOLD、metadata不正はINVALID_METADATA。いずれも成功にしない。変更対象外のbase/fork/recipe、真正な実行receipt、全入力・環境/依存の新実行等価性は別保証。現段階はsource/testのみ、Workflow・保護・権限変更なし。次段階で保護base側からの実呼出と、旧edited停止時の実正負・復旧を代表Draftで確認する。

mainが進んだ後、GitHubがPRのbase情報を古いまま合成mergeだけを新baseで作り直すことがある。この場合、旧候補treeは最新runのcheckout(親がPRのbase/headと一致するcommit)から得て、base前進分がPRと独立な場合に限りhistorical metadata-onlyとして扱う。重なりや不明は従来通り通常のnative再確認を要求する。


devflow自身の `pr-owner-metadata` はこのadmissionを呼ばない(2027-01-01)。`verify` が独立の必須checkとしてheadに結び付くため、本文/title編集の再判定は重複していた。編集時はbase付け替え後に `verify` が再実行されたかだけを確認する。以下の本番接続の記述は経緯で、共通コードと他consumer向けtemplateは別途整理する。

## devflow 本番接続候補・旧edited退役

#1368の非本番実証で通常本文編集とWAIT→軽量再判定、所有Issue不正拒否/修正復帰、base retarget拒否/後続編集での旧候補拒否、reopenedによる通常CI復旧を確認した。本文編集/retarget 5回の追加heavy runは0。通常KEEPは12/13 runner-job秒、旧heavy初回は102 runner-job秒（別実行時点、同一条件速度比ではない）。本番は既存main必須verifyとpr-owner-metadata（App15368）・main push・既存recipeを保持し、旧heavyのeditedのみ退役候補とする。独立metadataのeditedでは、承認済みmainのevent base SHAをcheckoutし、base側の共通判定器とworkflow blobを利用する。公開repoのGETのみ、追加token/権限なし。candidate validatorは従来通り後段で実行する。非main/fork/未受入recipeは成功扱いしない。既存通常CI経路で回復し、WAITは実run完了後に軽量jobのみ再実行する。base変更は承認対象が変わるため保守的に回復を要求する。実際のretargetではtree同一だったため異なるtreeのnative実負例ではない。

GitHubのsynthetic SHA再生成は、現行base/headの実親とtreeが一致することを既存Git原典で証明できればSHA差だけで再実行を要求しない。現行候補/metadata/最新native run再読と必須checkは維持。実証結果は#1121、#1368。本PRの正式Review/CI/統合後検証までは本番受入としない。自動回復の無人実行、全repo展開、一般実行receipt・環境/依存等価性は別。


## 実行中native CIの限定自動回復

#1368の実WAIT→軽量job再実行を、既存metadata gate内の限定再観測へ置換する。通常の一回判定は`wait_for_running=False`で利用可能。既定の実行入口はWAIT_NATIVEの場合だけ、既に同定済みのnative run IDを10秒間隔・最大6回GETする（通信時間別）。待機中にPR inventory・job一覧・recipe全体を反復取得しない。run ID/attempt/対象/workflow等の変化・取得不能はHOLD、回数上限はWAIT_NATIVEのまま失敗終了。完了観測は成功許可ではなく、現候補・最新run・実checkout・recipe・metadataの全判定を一度だけやり直す。新run起動・rerun・権限・スケジューラ追加なし。変更された候補・失敗した検証は従来の通常CI回復とし、無人での再検証起動は含めない。既存check保護とmain push維持。実待機の受入は本番反映後の通常PRで行う。


## 既存read CLIへのnative候補観測接続

`python -m tools.devflow_read_cli ci-candidate-evidence --repository OWNER/REPO --pr-number N --request-file FILE` は既存read CLIから同じ `read_native_candidate_evidence` を一回呼ぶ。UTF-8 JSON requestは `{"producer":{...}}` のみ。producerはNativeCandidateProducerの全field（repository_id, branch, workflow_id, workflow_path, workflow_blob_sha, checkout_prefix, required_jobs）を宣言し、required_jobsは [job名, [必要step名...]] の配列。未知field/型不正/重複JSON/混合targetはsource read前に拒否。OBSERVEDは0、UNKNOWNは2。producer_approval_verified/can_authorize_execution/can_authorize_mergeはfalse、既存can_skip_verification=false、tested_tree=nullを保持する。caller宣言は承認済みrecipeの証拠ではない。CLIはread-only、一回観測で待機/再実行せず、Workflow側の限定wait/統合権限を共有しない。当初のCLI単位ではMCP登録数/schema、token、runner、配備channelは不変。後続R2で `get_ci_candidate_evidence(repository, pr_number, request)` を同じparser・共通観測adapterへ接続する。既存toolの入力・出力schemaを維持し、追加toolは明示read-only。caller宣言を承認/実行receipt/skip/merge許可に昇格させず、private owner-hostのreceipt/pathを公開しない。実MCP配布・catalog更新の受入は別。


## 共通metadata admissionの実行入口

保護callerは承認済みsourceの `python -I -B tools/ci_metadata_edit_gate.py --base-root ABSOLUTE_BASE_ROOT` を候補checkout前に呼ぶ。GitHub Actionsのnative pull_request edited event・event base SHA・checkout rootを照合し、追跡済み `.devflow/native-ci-producer.json` のproducer field（workflow_blob_sha以外）と同じbaseのworkflow blobをGit objectから取得する。producer/recipeの未commit変更・PR本文・任意path・caller指定blobは読まない。既存parser/判定器/WAITを利用し、base/descriptor/recipe blobを結果へ記録。KEEPだけexit0、未知/不正/失敗は非zero。独立native verifyと保護callerによるsource/recipe承認は依然必須。公開repoの既存GET経路のみ、権限/runner/新MCP不変。Private読取や中央channelの動的承認・既存固定callerの自動追従は別受入。devflowの旧inlineをこの入口に置換するが、sourceとdescriptorのmain統合までは新しいedited callerはfail closedとなるため、本PRの本文を不要に編集しない。


## 参照型metadata callerの固定版代表接続

既存 `render_reference_verify_caller` と同じprotected host承認入口・`native-verify-v1` 固定resolverを利用して、`render_admitted_reference_metadata_caller` が薄いmetadata callerを生成する。従来のpackage-path modeをそのまま使用し、中央のvalidator/admission sourceを実行。候補repoに判定器/validatorを置かず、edited時の追跡済み固有producer/recipeだけを保護baseのGit objectから読む。非editedのowner metadataは中央sourceで検査し、候補checkoutを追加しない。既存native verifyは別途必須であり、同じ所有Issue規則と検証契約を適用できるrepoに限る。生成だけでは採用/保護/権限/CI省略の承認ではない。#1373 exact main 429c94f24ddebfd0873ca59beb6c74507b7a2f4a / tree9803200657baeaab76510dd0c84a7010bf2f653b / post-main49738732166 SUCCESS を前利用者承認の固定供給更新候補とする。従来Base channelsは保持。固定callerは代表検証用であり恒久的な個別pin更新は不採用。動的供給は#1349のimmutable release観測を既存hostで利用する候補とし、publisher governance・revocation・実Git tree照合・保護dispatcher・初回release承認を別受入する。現release一覧は空、Private GET/権限も未受入。実callerの配置・実動作検証は次工程。


## 動的release sourceの実取得境界（source-only）

既存#1349のimmutable release候補観測を `staged_release_source` に接続し、既存fixed Base hostのGit取得を `_checkout_exact_source` として共用する。protected hostが指定するreader・ReleaseChannel・隔離root・既存read-only Git runnerだけを使用、devflow固定repo/ID、exact commit/treeを確認する。Git source取得後は同一release ID/publisher/tag/published timeとtag先commitを既存identity判定で再読（native CI全体の再取得なし）。異なる/欠落/取得不能なpointerは失敗し、古いreleaseを自動探索しない。隔離一時rootは終了時に回収、sourceはimport/実行せず、結果 `RELEASE_SOURCE_STAGED` のcan_authorize_execution=falseを保持。既存固定Baseのcheckout契約・権限・workflowは不変。fixtureで実Git取得・tree違い・pointer変化・欠落・cleanupを検証。本単位は動的供給の取得境界であり本番dispatcher/publisher承認/失効契約ではない。GitHubのimmutable releaseもlatest/prerelease指定は変更可能（https://docs.github.com/en/repositories/releasing-projects-on-github/managing-releases-in-a-repository）。削除による暗黙の旧latest復帰を失効保証とせず、中央の明示昇格/rollback・失効時HOLDと実行直前の権限受入を別途成立させる。release作成・設定変更・権限追加・consumer採用なし。


## Release候補の既存承認policy照合

> この節のlatest照合・rollback操作は後掲「中央policy選択の一本化」で置換。その他の信頼境界は保持。

#1375の取得境界に、保護hostが別途承認した既存fixed policy bytes/digestを指定できる経路を追加する。新規台帳を設けず、`approved_release_requirement` は既存policy parser/digest、repo/ID/channel、branch/workflow/required jobs、exact commit/treeを利用する。policy不正・未選択latestはnative CI読取やGit fetch前にHOLD、tree不一致もfetch前にHOLD。選択された同一commit/treeのみ、既存一回のnative証拠取得と取得後pointer再読でstageする。旧releaseの暗黙復帰は許さず、明示rollbackも別途承認したpolicyの対象とlatestが一致することを必要条件とする。policy digestは結果に記録するが、自己申告digestやsource bytesは承認元の真正性を証明しない。既存source-only観測の互換性は維持し、両経路ともcan_authorize_execution=false。本番dispatcherは保護hostによる最新承認policyの取得・publisher authority・失効/rollback再確認を必須とし、観測単独の実行を許さない。中央policyの通常更新はconsumer個別変更なしで供給できる保護入口を別途受入する。既存workflow/権限/固定供給pinは不変。release公開なし。#1375の独立Reviewで判明した直接的な境界負例を併せて検証する。


## 中央policyのdata-only snapshot接続

固定hostから中央の既存policy TOMLとdigestだけをexact main commitのGit tree/blobに結び付けて取得する。既存read_scoped_tree_identity、get_file、固定parser/digestを再利用。通常blobのみ許可し、取得bytesからGit blob IDを再計算、SHA256と構造を検査する。既存staged_release_sourceへそのsnapshotを渡し、stage後にpolicy両blobを最新mainから再観測する。対象外のmain更新は同blobなら許容、policy変更・欠落・取得不能はHOLD。新台帳/実行コードの動的importなし。観測結果はpolicy_authority_verified=false/can_authorize_execution=false。中央branch governance・真正なpublisher admission・protected dispatcherの実行許可を別途成立させる必要があり、mainから読んだdigest自体を承認扱いしない。現行workflow/固定pin/権限/公開不変。形式不正と明示rollbackのfixtureも追加。


## 正式publisher承認後のdynamic metadata実行接続

利用者明示承認（2026-12-16、#1121 c7765149525）によりdevflowのみImmutable Releaseを有効化、owner ID79015263をnative-verify-v1の公開主体に指定。初回release ID484522074 は既存承認済み429c94f2/tree98032006、native main49738732166成功、immutable/tag/author実確認。固定Actionを独立したdispatcherとして拡張し、`dynamic-metadata` modeはLinux/public pull_requestのみ。既存protected native Git/subprocess準備・中央policy snapshot・Release stageを共用。host固定のpublisher/channel/required jobsと、独立したReleaseのauthor/immutable/tag、現中央policy commit/tree、native成功、実Git checkout、pointer/scope再照合の全部が一致した場合のみ、隔離sourceの既存metadata gateとvalidatorを子Python -I -Bで実行する。main policyのdigest単独、任意callerのpublisher/pin、候補コード、secret、固定版への暗黙fallbackは不可。edited時だけprotected baseの固有producerを参照。非成功はjob非成功、既存verify/merge権限を解除しない。固定verify/package-pathを維持。新生成callerは別途承認された固定dispatcher SHAを参照し、通常の中央release版更新とdispatcher自身の安全更新を区別する。既存main workflow/consumer切替は行わない。source受入後にpublic代表Draftで実Release実行・本文編集を検証、中央版変更時にconsumer tree不変を実証してから展開する。


## 中央policy選択の一本化（供給更新の停止を除去）

#1381は実GitHub Actionsで動的Releaseを取得し同HEAD本文編集のKEEP/追加heavy0（14秒）まで成功。独立consumer testapp #55/#56は初回供給を成功済み。現行の承認済みpolicyのcommit/treeとGitHub latestの二重選択は、別々の更新を不可避とし、切替途中に正当な旧版までHOLDする。latest指定の変更自体は、真正な公開主体やCI成功を追加証明しない。したがって承認済みpolicyを指定する実行側は、そのcommitから導いた exact release tag だけを取得・再取得する。未承認のrelease探索のみ従来のlatest観測を維持する。owner publisher ID・公開済みimmutable/non-draft/non-prerelease・release identity・exact tag commit・native成功・policy treeとGit checkout・stage後のpolicy scope再照合は全て保持。選択tag欠落・削除・変更・非成功時はHOLD、他版の探索/暗黙復帰なし。次版Releaseを事前公開しても既存選択は変化しない。通常昇格は別途承認・検証された中央policy変更の一回のみ、明示rollbackも有効な過去Releaseへの中央policy変更のみ。latestを移動するだけでは版変更/失効にならないため、失効は承認policyからの選択除去/変更または当該releaseの拒否条件で行う。既存公開主体・認証・権限・固定caller/productionは変更しない。供給機構受入前の固定dispatcher更新は一度だけ実施し、通常の供給版変更と区別する。実Release新規公開・実consumer更新は別受入。
