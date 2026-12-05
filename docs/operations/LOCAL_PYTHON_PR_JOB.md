# 固定PRのローカルCI実行入口（候補 / #541）

前提: 既存の保護側launcherが承認したsource版、固定policy SHA-256、同じownerの対象PRと正規GitHub接続、実行資源上限を供給する。この入口は新規認証・remote issuer・CI判定・Check・merge・常駐を所有しない。#1302の固定Pythonレシピだけを呼ぶ。

policyのキー: schema=local-python-pr-job.v1、repository、repository_id、private、pr、head（full SHA）、workflow_blob（reviewed verify.yml Git blob）、cli_module、runtime_assets（version, archive, sha256）。archiveは既に承認されたPython Build Standalone等のローカルtar.gz。全て通常UID所有・親0700・ファイル0600の保護領域。policy SHAは候補やPR本文から取得しない。固定headを更新するのは保護された既存dispatch/承認側の責務。

```shell
python -m tools.ci_local_pr_job --policy ABSOLUTE_FILE --policy-sha256 FULL_SHA256 --work-root ABSOLUTE_PRIVATE_DIR --receipt ABSOLUTE_NEW_PRIVATE_FILE
```

既存AutoRunnerの固定argvから一回起動できる。実行前後にnative GETでowner/PR/head/live mainを照合し、exact compare merge-base、Git commit、ローカル合成treeを検証。候補から環境/コマンドを選ばない。archiveを私有一時領域へコピーしdigest照合して展開、共通隔離検証部を利用。作業領域は終了時削除。結果は0600の新規ファイルに排他的・原子的に作成し、既存結果を上書きしない。stdoutは有限ステータスだけ。既存AutoRunnerの周期・排他を再利用し、新ledgerを作らない。

成功は同じローカル固定レシピの実行測定。GitHub hosted imageとの完全等価・保護collectorの真正性・正式merge/skip権限を証明しない。#1121のExecutionInputsに不完全な環境測定を流用しない。既存required Checkの維持、真正証拠の採否・保護供給・本番登録は別の受入。Privateレポの詳細は当該ownerに限定する。
