# 固定PRのローカルCI実行入口（候補 / #541）

前提: 既存の保護側launcherが承認したsource版、固定policy SHA-256、同じownerの対象PRと正規GitHub接続、実行資源上限を供給する。この入口は新規認証・remote issuer・CI判定・Check・merge・常駐を所有しない。#1302の固定Pythonレシピだけを呼ぶ。

policyのキー: schema=local-python-pr-job.v1、repository、repository_id、private、pr、head（full SHA）、workflow_blob（reviewed verify.yml Git blob）、cli_module、runtime_assets（version, archive, sha256）。archiveは既に承認されたPython Build Standalone等のローカルtar.gz。全て通常UID所有・親0700・ファイル0600の保護領域。policy SHAは候補やPR本文から取得しない。固定headを更新するのは保護された既存dispatch/承認側の責務。

```shell
python -m tools.ci_local_pr_job --policy ABSOLUTE_FILE --policy-sha256 FULL_SHA256 --work-root ABSOLUTE_PRIVATE_DIR --receipt ABSOLUTE_NEW_PRIVATE_FILE
```

既存AutoRunnerの固定argvから一回起動できる。実行前後にnative GETでowner/PR/head/live mainを照合し、exact compare merge-base、Git commit、ローカル合成treeを検証。候補から環境/コマンドを選ばない。archiveを私有一時領域へコピーしdigest照合して展開、共通隔離検証部を利用。作業領域は終了時削除。結果は0600の新規ファイルに排他的・原子的に作成し、既存結果を上書きしない。stdoutは有限ステータスだけ。既存AutoRunnerの周期・排他を再利用し、新ledgerを作らない。

成功は同じローカル固定レシピの実行測定。GitHub hosted imageとの完全等価・保護collectorの真正性・正式merge/skip権限を証明しない。#1121のExecutionInputsに不完全な環境測定を流用しない。既存required Checkの維持、真正証拠の採否・保護供給・本番登録は別の受入。Privateレポの詳細は当該ownerに限定する。

## 必要時のみの起動

CIには固定30分周期を設けない。保護された要求発行側が、必要な保証について既存有効証拠と候補の変更を判定し、必要な場合だけ不変のローカルpolicyと一意なJob IDを既存AutoRunnerへ登録する。scheduleは `{"type":"once"}`。即時の既存 `run --job`、または通常tickで未予約の要求を1回処理する。成功・失敗・中断・未知の既存予約は日付や時刻が変わっても再発火させない。新しい要求には新IDと必要性の確認が必要。同じIDの強制runもHOLD。完了済み測定が現候補と一致する場合は新しい実行要求自体を作らない。発行・正式証拠受入・不明attempt解決はAutoRunnerの責務ではない。新規schedulerや無条件pollingなし。既存tickは保守用・未予約要求回収用のまま。

### 一回要求の登録入口

既存の承認側が必要保証の不足を判定した時点でのみ、同じCLIの `--enqueue-state-dir STATE --receipt-dir RECEIPTS --expected-base FULL_SHA` を指定する（既存のpolicy/work-root引数も必要）。定期監視を追加しない。現在のowner/PR/head/baseを確認し、固定policyと候補から一意なIDを決定、既存runner.lockの下で同じjobs.jsonへ一回要求を登録する。登録済み・予約済み・結果存在時は再登録しない。次の既存tickで起動し、実行開始時にも要求baseを照合する。任意PR本文や外部未認証イベントから直接呼ばない。CI必要性の判断は既存#1121側の責務であり、この入口は自動merge・正式な証拠受入を付与しない。

## 実行環境の縮小と測定

固定stdlib/Git保証は Linux x86-64 のPython standalone archiveと、必要なGit/sh・loader・共有libraryの固定集合だけをprivate作業領域へコピーしread-onlyで供給する。ホスト/usr全体はbindしない。候補はこの集合や実行recipeを指定できない。#1121の既存測定器により実mounted file bytes、固定recipe、確認済みruntime archive digest、固定policy、kernel/platform/launcherを前後照合し、v3測定にlocal_execution_inputsを付す。kernel・ホスト管理者・保護launcherは信頼基盤。これはローカル固有保証の測定であり、hosted image等価性・第三者認証済みreceipt・正式merge権限ではない。既存Public分析専用worker、権限、credential、native gateを変更しない。

ローカルGit transportに必要な git-receive-pack/git-upload-pack は固定Gitバイナリへのhardlinkとして供給し、ネットワークは従来どおり無効。必要な修正後の再検証と同一要求の再発火を分離するため、一回要求ID v2に既存保証測定器のrecipe digestを含め、開始時と実測時に照合する。既存失敗/成功の予約は消さず、新要求は必要性判定後にだけ作る。

Git初期化の必要な互換性を保つため、標準templates/info/exclude（実機240bytes）のみを追加し、全templates/host libraryは供給しない。失敗工程の出力はreceiptと同じ私有領域へ上限32MiB・0600・排他的な固定名ログとして保存し、成功出力は既存digestだけとする。候補出力をpublic Issue/runner stdoutへ流さず、失敗原因取得のための再試験を避ける。

## 保護された既存callerからの必要性判定

`python -m tools.ci_local_demand` は既存owner-hostの認証済み直接観測を前提に、独立に固定した成功receipt digestと一回予約を照合し、現在候補・実環境・検証済みruntime archiveを再測定して既存#1121比較器へ渡す。CLIは通常の候補やremote eventに公開しない。既存実行結果をその場でhashして真正性とするのは禁止。信頼基盤は既存管理host/認証済みcollectorであり、同UID任意processやhost侵害に耐える第三者attestationではない。比較結果はnative CI/merge authorityではない。必要性RUNかつ既許可の固定local routeを保護callerが明示選択し、現在のnative未起動を照合した場合のみ `--enqueue-if-needed` で既存登録器へ接続する。その他はHOLD又はread-only判定。新timerや自動権限は追加しない。

一回要求v3は全ExecutionInputs（実tree・recipe・環境・依存・policy）のdigestを既存登録器に渡して同一保証をcoalesceする。baseのみの変化はIDに含めず、実行開始時に現在のbaseから合成して全入力digestを照合し、不一致なら試験前にHOLD。v2の過去予約は同一request_specで復元照合し保持する。新規登録とv3の試験開始前にexact headの現native run/jobをGETし、active・成功・開始済み試験・不足/変化した観測があればHOLD。既に人間が承認・選択した同一固定local routeには課金UI cacheの追加構成を要求しない。これは無料の読取・隔離試験だけであり、アカウント全体の自動route選択、現在のquota枯渇の主張、月次flag、native状態・課金・権限変更を認めない。自動route選択は#752の既存契約のまま。

## 検証対象の実投影（限定保証）

既定の v1 全tree保証は維持する。保護された明示選択Private policy v2には `source_roots`（昇順の重複なしtop-level名、.github/src/tests必須）を指定可能。既存Git合成treeからその実tree entryだけを `git mktree` で新しいtreeへ投影してcheckoutし、既存全blob/mode/extra-file検証・readonly sandboxをその投影treeに適用する。非選択データは試験から見えない。これは `fixed-local-stdlib-git-projection.v1` という別保証であり、旧全tree成功を転用せず、対象ごとの必要入力・互換性・代表実測を別途受入する。候補からscopeを選ばない。欠落root・不正entry・全tree合成競合はHOLD。receiptのhead/base/merge-baseは実合成時の原典、測定treeは投影treeのみ。baseが実行中に進んでも固定head再確認済みの過去測定は保存し、最新候補との同等性は主張しない。現在入力観測中にbaseが進んだ場合だけ1回、新baseの実投影を再計算し一致・観測安定を要求。実行登録後のbase進行は全入力pinで実行直前照合する。新しい保証の実本番採用・正式gate・Private全体への展開は別の受入。データ整合性/全tree保証を省略したとは扱わない。

## 単体試験だけの固定保証

明示選択Private policy v3 (`local-python-pr-job.v3`, `cli_module: null`) は全treeを既存検証器で実測し、固定unittest工程だけを指定済みPython版ごとに実行する。保証IDは `fixed-local-stdlib-unit.v1`。既存v1/v2のcompile/CLI工程を省略せず、別保証として区別する。receipt受入も同じ固定工程一覧を使用する。任意コマンド・候補指定の実行引数・依存installを許容しない。既存native gateの代替承認ではない。
