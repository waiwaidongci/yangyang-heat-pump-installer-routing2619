# yangyang-heat-pump-installer-routing

热泵安装商排序与服务能力。服务接收热泵安装转介线索相关操作，输出考虑时近性和安装能力的转介回执。
多个线索可合并为批次排期：优先安排最多住户，同户数取总推荐分最高的方案；已确认的预约照原约兑现，
未确认保留可改派但上门时间不得晚于原约。业务规则、数据对象及变化见 [业务说明](DOMAIN.md)。

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/batches.sqlite3 demo --scenario fixtures/batches.json
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/demo.sqlite3 serve
```

使用 Python 3.11.2。CLI、HTTP 服务和测试仅依赖标准库。已有 pytest 的环境可直接执行 `pytest -q`。

## 容器

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
docker compose down
```

Compose 默认绑定本机端口 19509，命名卷保留数据库。查看 [HTTP 接口](docs/API.md)、[运维说明](docs/OPERATIONS.md)与[业务演示](docs/SCENARIO.md)。
