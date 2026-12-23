# Library: a second app, with names of its own

Two small services, `desk` and `shelf`, with their own Prometheus, Loki and
Alertmanager in one namespace. Nothing in it uses a usual name: a service is a
`unit`, a request is a `library_calls_total`, and a failure is an `outcome` of
`crashed`. If Sentinel can watch it, no app's names are built in.

You need a running Sentinel, a Kubernetes cluster and `kubectl`.

```bash
kubectl create namespace library
kubectl -n library create configmap app --from-file=examples/library/app.py
kubectl apply -f examples/library/library.yaml
examples/library/connect.sh <sentinel url> <the same Sentinel, as pods reach it> <admin email>
```

The Alertmanager pod waits until the last command gives it its settings.

Then, in the dashboard:

1. Open Settings, then AI & metrics. Choose "Suggest from Prometheus", pick the
   suggested names and save. There are no CPU or memory metrics, so leave those
   two queries empty.
2. For the optional saturation query, use
   `max(library_busy_ratio{unit="$service"})`.
3. Make `shelf` fail, and `desk` with it:
   `kubectl -n library set env deploy/shelf FAIL_RATE=0.6`.

The alert `LookupsFailing` opens an incident a few minutes later. Setting
`FAIL_RATE` back to 0 resolves it. An investigation spends money only if a model
key is saved for the cluster.

`kubectl delete namespace library` removes all of it.
