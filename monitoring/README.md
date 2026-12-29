# Monitoring

One page that shows who calls the invoice API, what they asked and how it went, if the API and its model server are up and
have been, who logged in to the machine, how busy it and the graphics card are, and the errors. It only watches: the API runs as before, and works the same without it.

| Part | Does | Port |
|---|---|---|
| Grafana | the page | 3030 |
| Prometheus | keeps the numbers, 30 days or 10 GB | 9091, this machine only |
| Loki | keeps the logs, 14 days | 3110, this machine only |
| Alloy, and a small program for the graphics card | collect them, every 15 s | 12345 and 9835, this machine only |

## Start it

Needs Docker with the NVIDIA Container Toolkit, the invoice API and its model server running, about 3 GB on the disk
where Docker keeps its images, and up to 3.6 GB of memory (capped). It uses no graphics card memory.

```bash
monitoring/start.sh
```

The first start makes `monitoring/.env` with a password for Grafana, downloads the images, and then says which data
arrives. Open http://127.0.0.1:3030 as user `admin`. It comes back by itself after a reboot.

- **Data** goes to `~/invoice-monitoring`. For another disk: `MONITORING_DATA=/big/disk monitoring/start.sh` the first
  time, or `DATA` in `monitoring/.env`.
- **From other machines:** set `GRAFANA_BIND=0.0.0.0` in `monitoring/.env`, run `start.sh` again, and open the port:
  `sudo firewall-cmd --permanent --add-port=3030/tcp && sudo firewall-cmd --reload`.
  The password then travels as plain HTTP: office network only, or put HTTPS in front.
- **Turn it off:** `docker compose down` in this folder. The data stays.

## Good to know

- **"Who" is the name of the caller's key.** Give each person or program its own (`./add-caller.sh NAME` in the folder
  above); with one shared key, all are "shared key".
- **No bill text is collected.** The API's log has callers, file names and results, the model server's has times and
  counts. Besides those, the kernel's messages and the ssh logins are read, and no other container's log.
- **Logs are kept for 14 days, numbers for 30.** Change `retention_period` in `loki.yaml`, or `--storage.tsdb.retention.time`
  in `compose.yaml`.
- **The model server's numbers count everybody who uses it.** When the web app shares it, its chats are in there too.
- **"Invoice API" UP means that it answers.** When only the model is down, "Model server" says DOWN.
- **Prometheus and Loki have no password.** They listen on this machine only; keep it so.
- **Alloy can talk to Docker**, which it needs for the model server's log. That is as much power as an administrator has,
  so its port stays on this machine too.
- **If the whole machine is down, so is this.** Have another machine ask the API's `/health` as well.

The page is `grafana/dashboards/invoices.json`. Changes made in Grafana are not written back to it: use Export there,
and put the file here.
