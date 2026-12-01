#!/bin/bash
# Failover test in local Docker: fake cloud broker, proxy, mirror, fake module.
set -u
cd "$(dirname "$0")"
IMG=heatpump-mqtt-proxy-test
docker build -q -t $IMG .. >/dev/null
NET=hptest
MODE=${1:-plain}           # plain | tls
PORT=$([ "$MODE" = tls ] && echo 8883 || echo 1883)
cleanup() { docker rm -f hp-cloud hp-proxy hp-mirror hp-module >/dev/null 2>&1; docker network rm $NET >/dev/null 2>&1; }
cleanup; docker network create $NET >/dev/null
mkdir -p tmp/data && docker run --rm -v "$PWD/tmp:/x" alpine sh -c "rm -rf /x/data/*" && chmod 777 tmp/data && openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=cloud -keyout tmp/c.key -out tmp/c.crt 2>/dev/null
chmod 644 tmp/c.key
printf 'listener 1883\nallow_anonymous true\nlistener 8883\ncertfile /c/c.crt\nkeyfile /c/c.key\n' > tmp/cloud.conf
docker run -d --name hp-cloud --network $NET -v "$PWD/tmp:/c:ro" eclipse-mosquitto:2.0.20 mosquitto -c /c/cloud.conf >/dev/null
docker run -d --name hp-mirror --network $NET eclipse-mosquitto:2.0.20 mosquitto -c /mosquitto-no-auth.conf >/dev/null
sleep 1
docker run -d --name hp-proxy --network $NET -e PUBLIC_DNS= -e UPSTREAM_FALLBACK=hp-cloud -e MIRROR_HOST=hp-mirror \
  -e RETRY_MIN=3 -e RETRY_MAX=5 -e PING_TIMEOUT=3 -e STATS_INTERVAL=10 -v "$PWD/tmp/data:/data" -p 127.0.0.1:18099:8099 $IMG >/dev/null
docker run -d --name hp-cloudsub --rm --network $NET eclipse-mosquitto:2.0.20 mosquitto_sub -h hp-cloud -t dev/up -C 1 >/dev/null 2>&1 || true
docker run -d --name hp-mirrorsub --rm --network $NET eclipse-mosquitto:2.0.20 sh -c 'mosquitto_sub -h hp-mirror -v -t "heatpump/#" -W 60 > /dev/stdout' >/dev/null
sleep 2
docker run -d --name hp-module --network $NET --entrypoint python -v "$PWD:/t:ro" $IMG /t/fake_module.py hp-proxy $PORT $MODE 62 >/dev/null
pub() { docker run --rm --network $NET eclipse-mosquitto:2.0.20 mosquitto_pub -h hp-cloud -q 1 -t dev/cmd -m "$1"; }
sleep 4;  echo "== cloud -> module while online";            pub hello-online
sleep 3;  echo "== docker pause cloud (half-open link)";       docker pause hp-cloud >/dev/null
sleep 12; echo "== unpause + kill cloud (hard down)";          docker unpause hp-cloud >/dev/null; docker stop -t0 hp-cloud >/dev/null
sleep 8;  echo "== cloud back";                                docker start hp-cloud >/dev/null
sleep 10; echo "== cloud -> module after reconnect";           pub hello-after-reconnect
sleep 2;  echo "== web UI: force offline";  curl -s -X POST localhost:18099/api/cloud/offline; echo
sleep 3;  echo "== cloud -> module while forced offline (must NOT arrive)"; pub hello-while-forced
sleep 4;  echo "== web UI: status";  curl -s localhost:18099/api/status | python3 -c 'import json,sys;d=json.load(sys.stdin);print({k:d[k] for k in ("cloud","force_offline","messages_up","faked_acks","module_connected")}, d["sessions"])'
echo "== web UI: resume";  curl -s -X POST localhost:18099/api/cloud/online; echo
sleep 3;  echo "== cloud -> module after resume"; pub hello-after-resume
echo "== web UI checks: index $(curl -s -o /dev/null -w %{http_code} localhost:18099/) logs $(curl -s localhost:18099/api/logs) recent $(curl -s 'localhost:18099/api/recent?n=3' | head -c 150)"
FID=$(curl -s localhost:18099/api/formats | python3 -c 'import json,sys;d=json.load(sys.stdin);print(d["formats"][0]["id"])')
echo "== formats: $(curl -s localhost:18099/api/formats | python3 -c 'import json,sys;d=json.load(sys.stdin);print(d["known"],"known",d["new"],"new:",[(f["shape"]["dir"],f["shape"]["topic"],f["count"]) for f in d["formats"]])')"
echo "== format note+ack: $(curl -s -X POST --data-binary 'test note' localhost:18099/api/formats/$FID/note) $(curl -s -X POST localhost:18099/api/formats/all/ack) bad: $(curl -s -o /dev/null -w %{http_code} -X POST localhost:18099/api/formats/nope/ack) $(curl -s -o /dev/null -w %{http_code} localhost:18099/api/formats/$FID/ack)"
echo "== publishes tagged with a format: $(curl -s 'localhost:18099/api/recent?n=2000' | python3 -c 'import json,sys;r=[x for x in json.load(sys.stdin) if x["event"]=="publish" and not x.get("emulated")];print(sum("fmt" in x for x in r),"of",len(r))')"
echo "== SSE sample:"; timeout 3 curl -sN localhost:18099/api/events | head -3
echo "== bad paths: $(curl -s -o /dev/null -w %{http_code} localhost:18099/api/logs/..%2Fetc%2Fpasswd) $(curl -s -o /dev/null -w %{http_code} localhost:18099/api/cloud/offline)"
docker wait hp-module >/dev/null
echo; echo "######## fake module"; docker logs hp-module 2>&1 | grep -vE '^\s*$'
echo; echo "######## proxy";       docker logs hp-proxy 2>&1 | cut -c25-
echo; echo "######## traffic log (non-publish events + first publishes)"
grep -v '"publish"' tmp/data/*.jsonl; echo "publish lines: $(grep -c '"publish"' tmp/data/*.jsonl)"; grep -m2 '"publish"' tmp/data/*.jsonl
echo; echo "######## mirror: proxy topics"; docker logs hp-mirrorsub 2>&1 | grep proxy/
docker rm -f hp-mirrorsub >/dev/null 2>&1
cleanup
