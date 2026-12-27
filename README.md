# mcp-parallel-benchmark

DuckDBで検索するMCPサーバーを Amazon Bedrock AgentCore Runtime（V2、東京）に置き、検索を並列に呼んだときの速さを測る。
同じコンテナイメージをローカルのDockerでも測り、横に並べて比べる。

確かめることは4つ。

1. `def` で書いたツールに10本が同時に届いたとき、並列で動くか
2. 検索10本を何本ずつ同時に走らせると、一番早く終わるか
3. 立ち上げ直後の検索はどれだけ遅いか。その遅さは AgentCore だけで起きるのか
4. エージェント側で付けた通し番号を、MCPの `_meta` で渡せるか

AgentCore の同時リクエストと初回の遅さは、[前回の検証](https://github.com/tosi29/agentcore-v2-mcp-requests)でも測っている。

## 測定ケース

| ケース | 内容 | 繰り返し |
| :--- | :--- | :--- |
| 1 環境 | CPU数、メモリ、ライブラリの版 | 1回 |
| 2 待つだけ | 0.5秒待つツールを10本同時に呼ぶ（`def` と `async def`） | 10回（`async def` は1回） |
| 3 温まった台 | データを読み終えてから、検索10本を `limit` = 1・3・5・10 で呼ぶ | 行数ごとに10回 |
| 4 冷えた台 | 新しいセッションで検索を1本または10本、続けて2回呼ぶ。50MBの読み書きだけの速さも測る | 検索は5回、読み書きは3回 |
| 5 通し番号 | Strands と ADK から、検索10本同時を3往復呼ぶ。LLMは使わない | 1回ずつ |

* データは乱数で作った架空のもので、3万・30万・300万行のParquet（約2・22・215MB）。検索は、自由記述の4列への部分一致。
* ケース3は、1組（10本）を送ってから次の組まで1秒以上あける。休まず流すと毎秒約30本になり、AgentCore が424を返したため。
* 通信はどちらもStreamable HTTP。
* 新しいセッションは全部で46個。

## 準備

必要なもの：[uv](https://docs.astral.sh/uv/)、Docker。AgentCore で測るときは、Terraform 1.9以上、AWS CLI、AWSの認証情報も使う。

```bash
uv sync
```

## ローカルで測る

```bash
uv run bench run local --quick   # 動作確認（5分ほど）
uv run bench run local           # 本番（20〜30分）
```

イメージのビルドも一緒に行う。コンテナは2 CPU・8GBに制限し、新しいセッションのたびに作り直す。
その際、特権コンテナを使ってOSのファイルキャッシュを消す。消えるのは読み直せるキャッシュだけで、データには影響しない。Mac では Docker の仮想マシンの中だけが対象になる。

## AgentCoreで測る

東京リージョンに、ECRリポジトリ、IAMロール、Runtime、ロググループを1つずつ作る。
料金は1回の測定で1ドル未満の見込み（2026年12月の単価からの概算）。

```bash
export AWS_PROFILE=...   # 自分のプロファイル

terraform -chdir=infra init
terraform -chdir=infra apply   # イメージのビルドとpushも行う
export RUNTIME_ARN=$(terraform -chdir=infra output -raw runtime_arn)

uv run bench run agentcore --cases 1,2   # まず動くことを確かめる
uv run bench run agentcore               # 本番（22分ほど）
```

測り終えたら消す。

```bash
terraform -chdir=infra destroy
aws ecr describe-repositories --region ap-northeast-1 --repository-names mcp-parallel-benchmark   # RepositoryNotFoundException になればよい
```

* セッションは使い終わるたびに止める。止め損ねても、5分使われなければ終了する。
* 新しいセッションが100個を超える計測は始めない（`--max-sessions` で変えられる）。

## 結果

計測のたびに `results/<日時>-<接続先>/` ができる。このままコミットできるよう、ARN、アカウントID、認証情報は書き出さない。

| ファイル | 内容 |
| :--- | :--- |
| `calls.csv` | 呼び出し1本ごとの生データ |
| `meta.json` | 測定日時、環境、ライブラリの版、コミット |
| `summary.md` | ケースごとの表と判定 |

計測で分かったことは [results/README.md](results/README.md) に書いてある。

ローカルと AgentCore を並べたまとめは、次のコマンドで `results/REPORT.md` に作る。

```bash
uv run bench report results/<日時>-agentcore results/<日時>-local
```

一部だけ測り直すこともできる。同じ接続先の結果を続けて渡すと、後のものにある行数だけを差し替える。

```bash
uv run bench run agentcore --cases 3 --rows 30000
uv run bench report results/<日時>-agentcore results/<測り直した日時>-agentcore results/<日時>-local
```

`--quick` の結果は回数が少ないので、判断には使わない。
判定のしきい値は、測る前に決めて `bench/report.py` の先頭に置いている。

`calls.csv` の時間は秒で、内訳は次のとおり。

* `queue_s`：サーバーに届いてから、処理が始まるまで（`limit` による順番待ちを含む）
* `work_s`：処理そのもの
* `network_s`：残り。通信と、AgentCore を通る時間
* `read_mb` / `disk_read_mb`：処理の間にプロセスが読んだ量と、そのうちディスクから読んだ量。同時に動いた処理の分も含む

## 構成

```text
server/   MCPサーバー（コンテナに入れる側）とデータ生成
bench/    計測スクリプト、Strands・ADK の継承クラス（agents.py）、集計
infra/    AgentCore Runtime の Terraform
tests/    偽の AgentCore を使ったテスト
results/  測定結果
```

Strands と ADK の標準のMCPツールには、呼び出しごとに独自の値を `_meta` へ入れる口がない。
そのためライブラリは変更せず、`bench/agents.py` でクラスを継承して足している。ADK は内部メソッドを上書きしているので、版を固定している。

## テスト

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
terraform -chdir=infra fmt -check
```

AWSには接続しない。署名、セッションの切り替え、立ち上げ中の409、途中で落ちたときの動きは、偽の AgentCore（`tests/fake_agentcore.py`）で確かめる。
