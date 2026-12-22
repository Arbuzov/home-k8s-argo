import json
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from string import Template
from urllib.request import urlopen

import boto3
from botocore.config import Config


ENDPOINT = "http://localstack.localstack.svc.cluster.local:4566"
REGION = "us-east-1"
TEMPLATE = Template(Path(__file__).with_name("page.html").read_text(encoding="utf-8"))
SDK = boto3.Session(aws_access_key_id="test", aws_secret_access_key="test", region_name=REGION)
CONFIG = Config(connect_timeout=2, read_timeout=4, retries={"max_attempts": 0}, proxies={})
SERVICES = {
    "s3": ("S3", "Бакеты", "list_buckets", "Buckets", "Name"),
    "sqs": ("SQS", "Очереди", "list_queues", "QueueUrls", None),
    "dynamodb": ("DynamoDB", "Таблицы", "list_tables", "TableNames", None),
    "lambda": ("Lambda", "Функции", "list_functions", "Functions", "FunctionName"),
    "sns": ("SNS", "Темы", "list_topics", "Topics", "TopicArn"),
    "cloudformation": ("CloudFormation", "Стеки", "describe_stacks", "Stacks", "StackName"),
}
LABELS = {"available": "По запросу", "running": "Запущен", "disabled": "Отключён",
          "stopped": "Остановлен", "error": "Ошибка", "starting": "Запуск"}


def inventory(service, operation, key, field):
    with closing(SDK.client(service, endpoint_url=ENDPOINT, config=CONFIG)) as client:
        if client.can_paginate(operation):
            pages = client.get_paginator(operation).paginate(PaginationConfig={"MaxItems": 101})
        else:
            pages = [getattr(client, operation)()]
        names = []
        for page in pages:
            for item in page.get(key, []):
                name = item[field] if field else item
                if service == "sqs":
                    name = name.rsplit("/", 1)[-1]
                if service == "sns":
                    name = name.rsplit(":", 1)[-1]
                names.append(escape(name))
                if len(names) > 100:
                    return sorted(names)
        return sorted(names)


def card(service, state):
    title, kind, *query = SERVICES[service]
    count = "—"
    body = "Нет данных"
    if state == "available":
        body = "Сервис ещё не запущен"
    elif state == "running":
        try:
            names = inventory(service, *query)
            count = str(len(names)) if len(names) <= 100 else "100+"
            body = "".join(f"<li><code>{name}</code></li>" for name in names[:100])
            body = f"<ul>{body}</ul>" if names else "Ресурсов пока нет"
        except Exception as error:
            print(service, type(error).__name__)
            body = "Не удалось получить список"
    return (f'<article><header><div><h3>{title}</h3><small>{kind}</small></div>'
            f'<strong>{count}</strong></header><div class="items">{body}</div></article>')


def render():
    try:
        with urlopen(ENDPOINT + "/_localstack/health", timeout=4) as response:
            health = json.load(response)
        services = health["services"]
        version = escape(health["version"])
    except Exception as error:
        print("health", type(error).__name__)
        services, version = {}, "—"
    running = [name for name, state in services.items() if state == "running"]
    rows = []
    for name in sorted(services, key=lambda n: (n not in running, n)):
        state = services[name]
        css = "active" if state == "running" else "idle" if state == "available" else "warning"
        rows.append(f'<li class="{css}"><code>{escape(name)}</code>'
                    f'<span>{escape(LABELS.get(state, state))}</span></li>')
    cards = "".join(card(name, services.get(name)) for name in SERVICES)
    return TEMPLATE.substitute(
        version=version, region=REGION, status="Доступен" if services else "Нет связи",
        color="active" if services else "warning", cards=cards, total=len(rows),
        running=len(running), rows="".join(rows),
        updated=datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y · %H:%M:%S"),
    )


if __name__ == "__main__":
    while True:
        tmp = Path("/page/snapshot.tmp")
        tmp.write_text(render(), encoding="utf-8")
        tmp.replace("/page/dashboard.html")
        time.sleep(60)
