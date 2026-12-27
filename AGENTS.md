# mcp-parallel-benchmark

目的、使い方、構成は README.md を参照。

* コミットメッセージとドキュメントは日本語で書く。コミットは意味のまとまりごとに分け、`main` に直接pushする
* Python は uv、AWSのリソースは Terraform で管理する
* 公開リポジトリなので、ARN、アカウントID、認証情報、実データを入れない
* AWSへのデプロイと計測は人が実行する。エージェントはAWSの認証情報を使わない
* 計測の条件（`bench/cases.py`）や判定のしきい値（`bench/report.py`）を変えたら、README.md も直す。変更前の結果とは混ぜて比べない
