#!/usr/bin/env python3
"""
Real Kubernetes MCP Server

This MCP server directly uses the Kubernetes Python client library
instead of calling mock APIs. It provides production-ready Kubernetes
operations through the Model Context Protocol.
"""

import asyncio
import ipaddress
import logging
import os
import time
import json
from typing import Any, Dict, List, Optional

from kubernetes import client, config
from kubernetes.client.rest import ApiException
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field, field_validator

from spec_view import (
    format_container_spec,
    format_restarts,
    format_rollout_history,
    owned_replica_set_names,
    select_events,
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Initialize Kubernetes client
k8s_client = None
v1 = None
last_connection_attempt = 0
CONNECTION_RETRY_INTERVAL = 10 

# Bounded cache of relayed (api_server, token) -> ApiClient, so a
# multi-tenant control plane relaying different clusters' credentials across
# requests doesn't rebuild a client on every tool call.
_relay_k8s_client_cache: Dict[tuple, Any] = {}
_RELAY_K8S_CLIENT_CACHE_MAX = 8


def _relay_api_client():
    """A per-request ApiClient built from relayed cluster credentials, if any.

    Prefers a per-request relayed (api_server, token) pair — one control
    plane managing many Cluster rows — over this process's static
    single-tenant KUBECONFIG/in-cluster configuration, which remains the
    fallback for a self-hosted deployment that never relays per-cluster
    credentials.
    """
    try:
        from relay_credentials import get_relay_credential
    except ImportError:
        return None

    host = get_relay_credential("k8s_api_server")
    token = get_relay_credential("k8s_token")
    if not host or not token:
        return None

    cache_key = (host, token)
    cached = _relay_k8s_client_cache.get(cache_key)
    if cached is not None:
        return cached

    configuration = client.Configuration()
    configuration.host = host
    configuration.api_key = {"authorization": token}
    configuration.api_key_prefix = {"authorization": "Bearer"}
    configuration.verify_ssl = os.getenv(
        "RELAY_K8S_VERIFY_SSL", "true"
    ).strip().lower() not in ("0", "false", "no")
    relay_client = client.ApiClient(configuration)

    if len(_relay_k8s_client_cache) >= _RELAY_K8S_CLIENT_CACHE_MAX:
        _relay_k8s_client_cache.pop(next(iter(_relay_k8s_client_cache)))
    _relay_k8s_client_cache[cache_key] = relay_client
    return relay_client


def get_k8s_api() -> Optional[client.CoreV1Api]:
    """
    Get Kubernetes CoreV1Api, attempting to initialize if necessary.
    Implements lazy loading and backoff.
    """
    relay_client = _relay_api_client()
    if relay_client is not None:
        return client.CoreV1Api(relay_client)

    global k8s_client, v1, last_connection_attempt

    if v1:
        return v1

    # Check retry interval
    now = time.time()
    if now - last_connection_attempt < CONNECTION_RETRY_INTERVAL:
        return None

    last_connection_attempt = now

    try:
        initialize_kubernetes_client_logic()
        return v1
    except Exception as e:
        logger.error(f"❌ Failed to initialize Kubernetes client: {e}")
        return None

def get_apps_v1_api() -> Optional[client.AppsV1Api]:
    """Get AppsV1Api, ensuring connection exists."""
    relay_client = _relay_api_client()
    if relay_client is not None:
        return client.AppsV1Api(relay_client)

    global k8s_client
    get_k8s_api() # Trigger initialization if needed

    if k8s_client:
        return client.AppsV1Api(k8s_client)
    return None


def get_networking_v1_api() -> Optional[client.NetworkingV1Api]:
    """Get NetworkingV1Api, ensuring connection exists."""
    relay_client = _relay_api_client()
    if relay_client is not None:
        return client.NetworkingV1Api(relay_client)

    global k8s_client
    get_k8s_api()  # Trigger initialization if needed

    if k8s_client:
        return client.NetworkingV1Api(k8s_client)
    return None


def _format_owner_references(owner_references):
    return [
        {
            "kind": owner.kind,
            "name": owner.name,
            "uid": owner.uid,
            "controller": owner.controller,
            "block_owner_deletion": owner.block_owner_deletion,
        }
        for owner in (owner_references or [])
    ]


def _format_namespace_entry(namespace) -> Dict[str, Any]:
    return {
        "name": namespace.metadata.name,
        "phase": getattr(namespace.status, "phase", None),
        "labels": dict(namespace.metadata.labels or {}),
        "annotations": dict(namespace.metadata.annotations or {}),
        "creation_timestamp": namespace.metadata.creation_timestamp.isoformat()
        if namespace.metadata.creation_timestamp
        else None,
    }


def _format_pod_entry(pod) -> Dict[str, Any]:
    return {
        "name": pod.metadata.name,
        "namespace": pod.metadata.namespace,
        "phase": pod.status.phase,
        "node_name": pod.spec.node_name,
        "pod_ip": pod.status.pod_ip,
        "host_ip": pod.status.host_ip,
        "labels": dict(pod.metadata.labels or {}),
        "annotations": dict(pod.metadata.annotations or {}),
        "owner_references": _format_owner_references(pod.metadata.owner_references),
        "containers": [
            {
                "name": container.name,
                "image": container.image,
                "ports": [
                    {"container_port": port.container_port, "protocol": port.protocol}
                    for port in (container.ports or [])
                ],
            }
            for container in (pod.spec.containers or [])
        ],
        "container_statuses": [
            {
                "name": status.name,
                "ready": status.ready,
                **format_restarts(status),
                "image": getattr(status, "image", None),
                "image_id": getattr(status, "image_id", None),
            }
            for status in (pod.status.container_statuses or [])
        ],
        "start_time": pod.status.start_time.isoformat() if pod.status.start_time else None,
    }


def _format_service_entry(service) -> Dict[str, Any]:
    def _normalize_list(value):
        if value is None:
            return []
        if isinstance(value, str):
            return [value]
        return list(value)

    cluster_ips = _normalize_list(getattr(service.spec, "cluster_ips", None))
    external_ips = _normalize_list(getattr(service.spec, "external_ips", None))
    if not external_ips:
        external_ips = _normalize_list(getattr(service.spec, "external_i_ps", None))

    return {
        "name": service.metadata.name,
        "namespace": service.metadata.namespace,
        "type": service.spec.type,
        "cluster_ip": service.spec.cluster_ip,
        "cluster_ips": cluster_ips,
        "external_ips": external_ips,
        "selector": dict(service.spec.selector or {}),
        "session_affinity": service.spec.session_affinity,
        "ports": [
            {
                "name": port.name,
                "port": port.port,
                "target_port": getattr(port, "target_port", None),
                "node_port": getattr(port, "node_port", None),
                "protocol": port.protocol,
            }
            for port in (service.spec.ports or [])
        ],
        "labels": dict(service.metadata.labels or {}),
        "annotations": dict(service.metadata.annotations or {}),
    }


def _format_deployment_entry(deployment) -> Dict[str, Any]:
    return {
        "name": deployment.metadata.name,
        "namespace": deployment.metadata.namespace,
        "replicas": deployment.spec.replicas,
        "ready_replicas": deployment.status.ready_replicas or 0,
        "available_replicas": deployment.status.available_replicas or 0,
        "updated_replicas": deployment.status.updated_replicas or 0,
        "unavailable_replicas": deployment.status.unavailable_replicas or 0,
        "labels": dict(deployment.metadata.labels or {}),
        "selector": deployment.spec.selector.match_labels if deployment.spec.selector else {},
        "strategy": getattr(deployment.spec.strategy, "type", None),
        "creation_timestamp": deployment.metadata.creation_timestamp.isoformat()
        if deployment.metadata.creation_timestamp
        else None,
    }


def _format_network_policy_peer(peer) -> Dict[str, Any]:
    pod_selector = getattr(peer, "pod_selector", None)
    namespace_selector = getattr(peer, "namespace_selector", None)
    ip_block = getattr(peer, "ip_block", None)
    return {
        "pod_selector": dict(getattr(pod_selector, "match_labels", None) or {}) if pod_selector else None,
        "namespace_selector": dict(getattr(namespace_selector, "match_labels", None) or {})
        if namespace_selector
        else None,
        "ip_block_cidr": getattr(ip_block, "cidr", None) if ip_block else None,
    }


def _format_network_policy_entry(policy) -> Dict[str, Any]:
    spec = policy.spec
    pod_selector = getattr(spec, "pod_selector", None)
    ingress = [
        {"from": [_format_network_policy_peer(peer) for peer in (getattr(rule, "from_", None) or [])]}
        for rule in (spec.ingress or [])
    ]
    egress = [
        {"to": [_format_network_policy_peer(peer) for peer in (getattr(rule, "to", None) or [])]}
        for rule in (spec.egress or [])
    ]
    return {
        "name": policy.metadata.name,
        "namespace": policy.metadata.namespace,
        "pod_selector": dict(getattr(pod_selector, "match_labels", None) or {}),
        "policy_types": list(spec.policy_types or []),
        "ingress": ingress,
        "egress": egress,
        "labels": dict(policy.metadata.labels or {}),
    }


def _format_event_entry(event) -> Dict[str, Any]:
    involved_object = getattr(event, "involved_object", None) or getattr(event, "regarding", None)
    source = getattr(event, "source", None)
    # The scheduler fills event_time and series instead of first/last_timestamp;
    # kubectl falls back the same way.
    event_time = getattr(event, "event_time", None)
    series = getattr(event, "series", None)
    first_seen = getattr(event, "first_timestamp", None) or event_time
    last_seen = (
        getattr(event, "last_timestamp", None)
        or getattr(series, "last_observed_time", None)
        or event_time
    )
    return {
        "name": getattr(event.metadata, "name", None),
        "namespace": getattr(event.metadata, "namespace", None),
        "type": getattr(event, "type", None),
        "reason": getattr(event, "reason", None),
        "message": getattr(event, "message", None),
        "count": getattr(event, "count", None),
        "first_timestamp": first_seen.isoformat() if first_seen else None,
        "last_timestamp": last_seen.isoformat() if last_seen else None,
        "involved_object": {
            "kind": getattr(involved_object, "kind", None),
            "name": getattr(involved_object, "name", None),
            "namespace": getattr(involved_object, "namespace", None),
            "uid": getattr(involved_object, "uid", None),
        },
        "source": {
            "component": getattr(source, "component", None),
            "host": getattr(source, "host", None),
        },
    }


def _format_endpoints_entry(endpoints) -> Dict[str, Any]:
    subsets = []
    for subset in endpoints.subsets or []:
        subsets.append(
            {
                "addresses": [
                    {
                        "ip": address.ip,
                        "node_name": getattr(address, "node_name", None),
                        "target_ref": {
                            "kind": getattr(address.target_ref, "kind", None) if address.target_ref else None,
                            "name": getattr(address.target_ref, "name", None) if address.target_ref else None,
                            "namespace": getattr(address.target_ref, "namespace", None) if address.target_ref else None,
                        },
                    }
                    for address in (subset.addresses or [])
                ],
                "not_ready_addresses": [
                    {
                        "ip": address.ip,
                        "node_name": getattr(address, "node_name", None),
                    }
                    for address in (subset.not_ready_addresses or [])
                ],
                "ports": [
                    {
                        "name": port.name,
                        "port": port.port,
                        "protocol": port.protocol,
                    }
                    for port in (subset.ports or [])
                ],
            }
        )

    return {
        "name": endpoints.metadata.name,
        "namespace": endpoints.metadata.namespace,
        "subsets": subsets,
    }

def initialize_kubernetes_client_logic():
    """Internal logic to initialize the client."""
    global k8s_client, v1
    
    # Check for API Server Host override (e.g. for Kind on Docker Host)
    api_server_host = os.getenv("KUBERNETES_API_SERVER_HOST")
    kubeconfig_path = os.getenv("KUBECONFIG") or os.path.expanduser("~/.kube/config")

    if api_server_host and kubeconfig_path and os.path.exists(kubeconfig_path):
        logger.info(f"🔧 Patching kubeconfig to use host: {api_server_host}")
        import yaml
        
        with open(kubeconfig_path, 'r') as f:
            config_data = yaml.safe_load(f)
        
        # Patch the server URL in all clusters
        for cluster in config_data.get('clusters', []):
            server_url = cluster.get('cluster', {}).get('server', '')
            if '127.0.0.1' in server_url or 'localhost' in server_url:
                # Replace 127.0.0.1 or localhost with the docker host alias
                new_url = server_url.replace('127.0.0.1', api_server_host).replace('localhost', api_server_host)
                cluster['cluster']['server'] = new_url
                logger.info(f"   - Patched cluster '{cluster.get('name')}' server to: {new_url}")
        
        # Save patched config to temp file
        patched_config_path = "/tmp/kubeconfig_patched"
        with open(patched_config_path, 'w') as f:
            yaml.dump(config_data, f)
        
        # Load the patched config
        config.load_kube_config(config_file=patched_config_path)
        configuration = client.Configuration.get_default_copy()
        configuration.verify_ssl = False
        configuration.assert_hostname = False
        client.Configuration.set_default(configuration)
        logger.info(f"✅ Loaded PATCHED Kubernetes config from {patched_config_path}")

    # Try in-cluster config first (if running in a pod and no override active)
    elif not os.getenv("KUBERNETES_API_SERVER_HOST"):
        try:
            config.load_incluster_config()
            logger.info("✅ Loaded in-cluster Kubernetes config")
        except config.ConfigException:
            # Fall back to local kubeconfig
            if os.path.exists(kubeconfig_path):
                config.load_kube_config(config_file=kubeconfig_path)
                logger.info(f"✅ Loaded Kubernetes config from {kubeconfig_path}")
            else:
                logger.warning(f"⚠️ Kubeconfig not found at {kubeconfig_path}")
                raise Exception(f"Kubeconfig missing at {kubeconfig_path}")
    else:
            # Fallback if patch logic didn't trigger but env var was set (e.g. invalid path)
            if os.path.exists(kubeconfig_path):
                config.load_kube_config(config_file=kubeconfig_path)
            else:
                config.load_kube_config()

    # Create API client
    k8s_client = client.ApiClient()
    v1 = client.CoreV1Api(k8s_client)
    logger.info("✅ Kubernetes client initialized successfully")


# Create FastMCP server
port = int(os.getenv("HTTP_PORT", "3000"))
host = os.getenv("HOST", "0.0.0.0")

mcp = FastMCP("k8s-real-mcp-server", host=host, port=port)


# Tool parameter models
class GetPodStatusParams(BaseModel):
    """Parameters for get_pod_status tool."""
    pod_name: str = Field(..., description="Name of the pod")
    namespace: str = Field(default="default", description="Kubernetes namespace")


class GetDeploymentStatusParams(BaseModel):
    """Parameters for get_deployment_status tool."""
    deployment_name: str = Field(..., description="Name of the deployment")
    namespace: str = Field(default="default", description="Kubernetes namespace")


class GetDeploymentSpecParams(BaseModel):
    """Parameters for get_deployment_spec tool."""
    deployment_name: str = Field(..., description="Name of the deployment")
    namespace: str = Field(default="default", description="Kubernetes namespace")
    container: Optional[str] = Field(
        None, description="Only report this container (default: all containers)"
    )


class GetRolloutHistoryParams(BaseModel):
    """Parameters for get_rollout_history tool."""
    deployment_name: str = Field(..., description="Name of the deployment")
    namespace: str = Field(default="default", description="Kubernetes namespace")
    limit: int = Field(default=5, ge=1, le=10, description="Newest revisions to return")


class GetNodeStatusParams(BaseModel):
    """Parameters for get_node_status tool."""
    node_name: Optional[str] = Field(None, description="Specific node name (optional)")


class ListNamespacesParams(BaseModel):
    """Parameters for list_namespaces tool."""

    limit: int = Field(default=100, ge=1, le=1000, description="Maximum number of namespaces to return")


class ListPodsParams(BaseModel):
    """Parameters for list_pods tool."""

    namespace: Optional[str] = Field(
        None, description="Namespace to filter by, or omit for all namespaces"
    )
    label_selector: Optional[str] = Field(None, description="Label selector to filter pods")
    pod_ip: Optional[str] = Field(
        None, description="Return only the pod that has this IP address"
    )
    limit: int = Field(default=200, ge=1, le=2000, description="Maximum number of pods to return")

    @field_validator("pod_ip")
    @classmethod
    def _one_address(cls, value: Optional[str]) -> Optional[str]:
        # It goes into a field selector, where a comma would add a clause.
        return str(ipaddress.ip_address(value.strip())) if value else None


class ListServicesParams(BaseModel):
    """Parameters for list_services tool."""

    namespace: Optional[str] = Field(
        None, description="Namespace to filter by, or omit for all namespaces"
    )
    label_selector: Optional[str] = Field(None, description="Label selector to filter services")
    limit: int = Field(default=200, ge=1, le=2000, description="Maximum number of services to return")


class ListDeploymentsParams(BaseModel):
    """Parameters for list_deployments tool."""

    namespace: Optional[str] = Field(
        None, description="Namespace to filter by, or omit for all namespaces"
    )
    limit: int = Field(default=200, ge=1, le=2000, description="Maximum number of deployments to return")


class ListNetworkPoliciesParams(BaseModel):
    """Parameters for list_network_policies tool."""

    namespace: Optional[str] = Field(
        None, description="Namespace to filter by, or omit for all namespaces"
    )
    label_selector: Optional[str] = Field(None, description="Label selector to filter network policies")
    limit: int = Field(default=200, ge=1, le=2000, description="Maximum number of network policies to return")


class ListEventsParams(BaseModel):
    """Parameters for list_events tool."""

    namespace: Optional[str] = Field(
        None, description="Namespace to filter by, or omit for all namespaces"
    )
    involved_object_name: Optional[str] = Field(
        None,
        description=(
            "Only return events about this resource. A Deployment's name also "
            "returns events on its ReplicaSets and pods"
        ),
    )
    limit: int = Field(default=200, ge=1, le=2000, description="Maximum number of events to return")


class GetServiceEndpointsParams(BaseModel):
    """Parameters for get_service_endpoints tool."""

    service_name: str = Field(..., description="Name of the Kubernetes service")
    namespace: str = Field(default="default", description="Kubernetes namespace")


class GetPodLogsParams(BaseModel):
    """Parameters for get_pod_logs tool."""

    pod_name: str = Field(..., description="Name of the pod")
    namespace: str = Field(default="default", description="Kubernetes namespace")
    container: Optional[str] = Field(None, description="Optional container name")
    tail_lines: int = Field(default=200, ge=1, le=2000, description="Maximum log lines to return")
    timestamps: bool = Field(default=False, description="Include timestamps in logs")


# Implementation Helpers

async def handle_get_pod_status(params: GetPodStatusParams) -> str:
    """Get pod status using Kubernetes API."""
    logger.info(f"Getting pod status: {params.pod_name} in namespace {params.namespace}")

    api = get_k8s_api()
    if not api:
        return "Error: Kubernetes client not initialized. Cluster might be unreachable."

    # Run in thread pool to avoid blocking
    loop = asyncio.get_event_loop()
    try:
        pod = await loop.run_in_executor(
            None, api.read_namespaced_pod_status, params.pod_name, params.namespace
        )

        # Format response
        result = {
            "name": pod.metadata.name,
            "namespace": pod.metadata.namespace,
            "phase": pod.status.phase,
            "conditions": [
                {
                    "type": c.type,
                    "status": c.status,
                    "reason": c.reason,
                    "message": c.message,
                }
                for c in (pod.status.conditions or [])
            ],
            "container_statuses": [
                {
                    "name": cs.name,
                    "ready": cs.ready,
                    **format_restarts(cs),
                    "state": {
                        "running": cs.state.running is not None,
                        "waiting": (
                            {"reason": cs.state.waiting.reason, "message": cs.state.waiting.message}
                            if cs.state.waiting
                            else None
                        ),
                        "terminated": (
                            {
                                "exit_code": cs.state.terminated.exit_code,
                                "reason": cs.state.terminated.reason,
                            }
                            if cs.state.terminated
                            else None
                        ),
                    },
                }
                for cs in (pod.status.container_statuses or [])
            ],
            "pod_ip": pod.status.pod_ip,
            "host_ip": pod.status.host_ip,
            "start_time": pod.status.start_time.isoformat() if pod.status.start_time else None,
        }

        return json.dumps(result, separators=(",", ":"), default=str)
    except Exception as e:
        logger.error(f"Error getting pod status: {e}")
        return f"Error getting pod status: {e}"


async def handle_get_deployment_status(params: GetDeploymentStatusParams) -> str:
    """Get deployment status using Kubernetes API."""
    logger.info(
        f"Getting deployment status: {params.deployment_name} in namespace {params.namespace}"
    )

    apps_v1 = get_apps_v1_api()
    if not apps_v1:
        return "Error: Kubernetes client not initialized."

    # Run in thread pool to avoid blocking
    loop = asyncio.get_event_loop()
    try:
        deployment = await loop.run_in_executor(
            None,
            apps_v1.read_namespaced_deployment_status,
            params.deployment_name,
            params.namespace,
        )

        result = {
            "name": deployment.metadata.name,
            "namespace": deployment.metadata.namespace,
            "replicas": deployment.spec.replicas,
            "ready_replicas": deployment.status.ready_replicas or 0,
            "available_replicas": deployment.status.available_replicas or 0,
            "unavailable_replicas": deployment.status.unavailable_replicas or 0,
            "updated_replicas": deployment.status.updated_replicas or 0,
            "conditions": [
                {
                    "type": c.type,
                    "status": c.status,
                    "reason": c.reason,
                    "message": c.message,
                }
                for c in (deployment.status.conditions or [])
            ],
        }

        return json.dumps(result, separators=(",", ":"), default=str)
    except Exception as e:
        logger.error(f"Error getting deployment status: {e}")
        return f"Error getting deployment status: {e}"


async def handle_get_deployment_spec(params: GetDeploymentSpecParams) -> str:
    """Read what a deployment is configured to run: image, env, resources."""
    logger.info(
        f"Getting deployment spec: {params.deployment_name} in namespace {params.namespace}"
    )

    apps_v1 = get_apps_v1_api()
    if not apps_v1:
        return "Error: Kubernetes client not initialized."

    try:
        deployment = await asyncio.to_thread(
            apps_v1.read_namespaced_deployment,
            params.deployment_name,
            params.namespace,
        )
    except Exception as e:
        logger.error(f"Error getting deployment spec: {e}")
        return f"Error getting deployment spec: {e}"

    template_spec = deployment.spec.template.spec
    containers = [
        format_container_spec(spec)
        for spec in (template_spec.containers or [])
        if not params.container or spec.name == params.container
    ]
    if params.container and not containers:
        return (
            f"Error: container '{params.container}' not found in deployment "
            f"'{params.deployment_name}'"
        )

    annotations = dict(deployment.metadata.annotations or {})
    # The Progressing condition's lastUpdateTime is the closest thing to "when
    # was this spec last changed", which is what correlates a config cause with
    # an alert's onset.
    last_rollout = None
    for condition in (deployment.status.conditions or []):
        if condition.type == "Progressing" and condition.last_update_time:
            last_rollout = condition.last_update_time

    result = {
        "name": deployment.metadata.name,
        "namespace": deployment.metadata.namespace,
        "replicas": deployment.spec.replicas,
        "revision": annotations.get("deployment.kubernetes.io/revision"),
        "last_rollout": last_rollout,
        "containers": containers,
        "init_containers": [
            format_container_spec(spec)
            for spec in (template_spec.init_containers or [])
        ],
        "kubectl_equivalent": (
            f"kubectl get deployment/{params.deployment_name} "
            f"-n {params.namespace} -o yaml"
        ),
        # A declared value reads, to an agent mid-investigation, exactly like
        # the running one. It is not: a service that can be reconfigured at
        # runtime leaves this pod template byte-identical when it changes.
        # Only the result can say so.
        "scope": {
            "shows": (
                "the DECLARED pod template held in the Kubernetes API - what "
                "this deployment asks the kubelet to start"
            ),
            "does_not_show": (
                "the running process's effective configuration. Anything the "
                "service can change after startup - its own admin/config API, a "
                "feature-flag service, a config file it re-reads - is invisible "
                "here, and changing it leaves this pod template identical."
            ),
            "not_evidence_of_runtime_state": (
                "Every value here is a STARTUP DEFAULT, not necessarily the "
                "current one, and a setting that is absent is not a setting "
                "that is off. A flag reading 'false' or '0' in this block can "
                "be live and on right now. Do not confirm OR rule out a "
                "hypothesis about live behaviour from here - check runtime "
                "signals: metrics, logs, or the service's own config endpoint."
            ),
        },
    }
    return json.dumps(result, separators=(",", ":"), default=str)


async def _read_deployment_and_replica_sets(apps_v1, name: str, namespace: str):
    """A Deployment and the ReplicaSets its selector lists.

    Ownership, not the selector, decides membership (``_owned_by`` checks it),
    so a selector with only matchExpressions lists the namespace's ReplicaSets
    and lets ownership filter them.
    """
    deployment = await asyncio.to_thread(apps_v1.read_namespaced_deployment, name, namespace)
    selector = getattr(deployment.spec.selector, "match_labels", None) or {}
    label_selector = ",".join(f"{key}={value}" for key, value in sorted(selector.items()))
    replica_sets = await asyncio.to_thread(
        apps_v1.list_namespaced_replica_set,
        namespace,
        label_selector=label_selector or None,
    )
    return deployment, replica_sets.items or []


async def handle_get_rollout_history(params: GetRolloutHistoryParams) -> str:
    """A deployment's retained revisions and what each rollout changed."""
    logger.info(
        f"Getting rollout history: {params.deployment_name} in namespace {params.namespace}"
    )

    apps_v1 = get_apps_v1_api()
    if not apps_v1:
        return "Error: Kubernetes client not initialized."

    try:
        deployment, replica_sets = await _read_deployment_and_replica_sets(
            apps_v1, params.deployment_name, params.namespace
        )
    except Exception as e:
        logger.error(f"Error getting rollout history: {e}")
        return f"Error getting rollout history: {e}"

    result = format_rollout_history(deployment, replica_sets, params.limit)
    return json.dumps(result, separators=(",", ":"), default=str)


async def handle_get_node_status(params: GetNodeStatusParams) -> str:
    """Get node status using Kubernetes API."""
    
    api = get_k8s_api()
    if not api:
        return "Error: Kubernetes client not initialized."

    loop = asyncio.get_event_loop()
    try:
        if params.node_name:
            logger.info(f"Getting node status: {params.node_name}")
            node = await loop.run_in_executor(None, api.read_node_status, params.node_name)
            nodes = [node]
        else:
            logger.info("Getting status of all nodes")
            node_list = await loop.run_in_executor(None, api.list_node)
            nodes = node_list.items

        result = []
        for node in nodes:
            node_info = {
                "name": node.metadata.name,
                "conditions": [
                    {
                        "type": c.type,
                        "status": c.status,
                        "reason": c.reason,
                        "message": c.message,
                    }
                    for c in (node.status.conditions or [])
                ],
                "addresses": [
                    {"type": addr.type, "address": addr.address}
                    for addr in (node.status.addresses or [])
                ],
                "allocatable": dict(node.status.allocatable) if node.status.allocatable else {},
                "capacity": dict(node.status.capacity) if node.status.capacity else {},
            }
            result.append(node_info)

        return json.dumps(result, separators=(",", ":"), default=str)
    except Exception as e:
        logger.error(f"Error getting node status: {e}")
        return f"Error getting node status: {e}"


async def handle_list_namespaces(params: ListNamespacesParams) -> str:
    """List Kubernetes namespaces."""
    logger.info(f"Listing namespaces (limit: {params.limit})")

    api = get_k8s_api()
    if not api:
        return "Error: Kubernetes client not initialized."

    try:
        namespace_list = await asyncio.to_thread(api.list_namespace)
        namespaces = [_format_namespace_entry(namespace) for namespace in namespace_list.items[: params.limit]]
        return json.dumps({"count": len(namespaces), "namespaces": namespaces}, separators=(",", ":"), default=str)
    except Exception as e:
        logger.error(f"Error listing namespaces: {e}")
        return f"Error listing namespaces: {e}"


async def handle_list_pods(params: ListPodsParams) -> str:
    """List pods in the cluster."""
    logger.info(
        f"Listing pods (namespace: {params.namespace!r}, label_selector: {params.label_selector!r}, "
        f"pod_ip: {params.pod_ip!r}, limit: {params.limit})"
    )

    api = get_k8s_api()
    if not api:
        return "Error: Kubernetes client not initialized."

    filters: Dict[str, Any] = {"label_selector": params.label_selector}
    if params.pod_ip:
        filters["field_selector"] = f"status.podIP={params.pod_ip}"
    try:
        if params.namespace:
            pod_list = await asyncio.to_thread(
                api.list_namespaced_pod, params.namespace, **filters
            )
        else:
            pod_list = await asyncio.to_thread(
                api.list_pod_for_all_namespaces, **filters
            )

        pods = [_format_pod_entry(pod) for pod in pod_list.items[: params.limit]]
        return json.dumps(
            {"count": len(pods), "namespace": params.namespace, "pods": pods},
            separators=(",", ":"),
            default=str,
        )
    except Exception as e:
        logger.error(f"Error listing pods: {e}")
        return f"Error listing pods: {e}"


async def handle_list_services(params: ListServicesParams) -> str:
    """List services in the cluster."""
    logger.info(
        f"Listing services (namespace: {params.namespace!r}, label_selector: {params.label_selector!r}, limit: {params.limit})"
    )

    api = get_k8s_api()
    if not api:
        return "Error: Kubernetes client not initialized."

    try:
        if params.namespace:
            service_list = await asyncio.to_thread(
                api.list_namespaced_service,
                params.namespace,
                label_selector=params.label_selector,
            )
        else:
            service_list = await asyncio.to_thread(
                api.list_service_for_all_namespaces,
                label_selector=params.label_selector,
            )

        services = [_format_service_entry(service) for service in service_list.items[: params.limit]]
        return json.dumps(
            {"count": len(services), "namespace": params.namespace, "services": services},
            separators=(",", ":"),
            default=str,
        )
    except Exception as e:
        logger.error(f"Error listing services: {e}")
        return f"Error listing services: {e}"


async def handle_list_deployments(params: ListDeploymentsParams) -> str:
    """List deployments in the cluster."""
    logger.info(f"Listing deployments (namespace: {params.namespace!r}, limit: {params.limit})")

    apps_v1 = get_apps_v1_api()
    if not apps_v1:
        return "Error: Kubernetes client not initialized."

    try:
        if params.namespace:
            deployment_list = await asyncio.to_thread(apps_v1.list_namespaced_deployment, params.namespace)
        else:
            deployment_list = await asyncio.to_thread(apps_v1.list_deployment_for_all_namespaces)

        deployments = [_format_deployment_entry(deployment) for deployment in deployment_list.items[: params.limit]]
        return json.dumps(
            {"count": len(deployments), "namespace": params.namespace, "deployments": deployments},
            separators=(",", ":"),
            default=str,
        )
    except Exception as e:
        logger.error(f"Error listing deployments: {e}")
        return f"Error listing deployments: {e}"


async def handle_list_network_policies(params: ListNetworkPoliciesParams) -> str:
    """List NetworkPolicies in the cluster."""
    logger.info(
        f"Listing network policies (namespace: {params.namespace!r}, label_selector: {params.label_selector!r}, limit: {params.limit})"
    )

    networking_v1 = get_networking_v1_api()
    if not networking_v1:
        return "Error: Kubernetes client not initialized."

    try:
        if params.namespace:
            policy_list = await asyncio.to_thread(
                networking_v1.list_namespaced_network_policy,
                params.namespace,
                label_selector=params.label_selector,
            )
        else:
            policy_list = await asyncio.to_thread(
                networking_v1.list_network_policy_for_all_namespaces,
                label_selector=params.label_selector,
            )

        policies = [_format_network_policy_entry(policy) for policy in policy_list.items[: params.limit]]
        return json.dumps(
            {"count": len(policies), "namespace": params.namespace, "network_policies": policies},
            separators=(",", ":"),
            default=str,
        )
    except Exception as e:
        logger.error(f"Error listing network policies: {e}")
        return f"Error listing network policies: {e}"


async def _replica_sets_named_for(
    name: Optional[str], namespace: Optional[str]
) -> tuple[Optional[List[str]], Optional[str]]:
    """(ReplicaSet names if ``name`` is a Deployment, why that could not be read)."""
    if not name:
        return None, None
    if not namespace:
        return None, "no namespace was given"
    apps_v1 = get_apps_v1_api()
    if not apps_v1:
        return None, "Kubernetes client not initialized"
    try:
        deployment, replica_sets = await _read_deployment_and_replica_sets(
            apps_v1, name, namespace
        )
    except Exception as e:
        status = getattr(e, "status", None)
        if status == 404:
            return None, None
        logger.error(f"Error reading deployment {name} for its events: {e}")
        return None, f"{type(e).__name__}, status {status}"
    return owned_replica_set_names(deployment, replica_sets), None


async def handle_list_events(params: ListEventsParams) -> str:
    """List recent Kubernetes events."""
    logger.info(
        f"Listing events (namespace: {params.namespace!r}, involved_object_name: {params.involved_object_name!r}, limit: {params.limit})"
    )

    api = get_k8s_api()
    if not api:
        return "Error: Kubernetes client not initialized."

    try:
        if params.namespace:
            event_list = await asyncio.to_thread(api.list_namespaced_event, params.namespace)
        else:
            event_list = await asyncio.to_thread(api.list_event_for_all_namespaces)

        events = [_format_event_entry(event) for event in event_list.items]
        # Read after the events: a rollout in between adds a ReplicaSet whose
        # events are not in the list yet, rather than losing one whose are.
        replica_sets, lookup_error = await _replica_sets_named_for(
            params.involved_object_name, params.namespace
        )
        result = select_events(
            events,
            params.involved_object_name,
            params.limit,
            replica_sets=replica_sets,
            lookup_error=lookup_error,
        )
        return json.dumps(
            {"namespace": params.namespace, **result}, separators=(",", ":"), default=str
        )
    except Exception as e:
        logger.error(f"Error listing events: {e}")
        return f"Error listing events: {e}"


async def handle_get_service_endpoints(params: GetServiceEndpointsParams) -> str:
    """Get endpoint information for a service."""
    logger.info(f"Getting endpoints for service: {params.service_name} in namespace {params.namespace}")

    api = get_k8s_api()
    if not api:
        return "Error: Kubernetes client not initialized."

    try:
        endpoints = await asyncio.to_thread(api.read_namespaced_endpoints, params.service_name, params.namespace)
        return json.dumps(_format_endpoints_entry(endpoints), separators=(",", ":"), default=str)
    except Exception as e:
        logger.error(f"Error getting service endpoints: {e}")
        return f"Error getting service endpoints: {e}"


async def handle_get_pod_logs(params: GetPodLogsParams) -> str:
    """Read recent logs from a pod."""
    logger.info(
        f"Reading pod logs: {params.pod_name} in namespace {params.namespace} (container: {params.container!r}, tail_lines: {params.tail_lines})"
    )

    api = get_k8s_api()
    if not api:
        return "Error: Kubernetes client not initialized."

    try:
        log_text = await asyncio.to_thread(
            api.read_namespaced_pod_log,
            params.pod_name,
            params.namespace,
            container=params.container,
            tail_lines=params.tail_lines,
            timestamps=params.timestamps,
        )
        return json.dumps(
            {
                "pod_name": params.pod_name,
                "namespace": params.namespace,
                "container": params.container,
                "tail_lines": params.tail_lines,
                "timestamps": params.timestamps,
                "content": log_text,
            },
            separators=(",", ":"),
        )
    except Exception as e:
        logger.error(f"Error reading pod logs: {e}")
        return f"Error reading pod logs: {e}"


# fastmcp Tools

@mcp.tool()
async def check_k8s_health() -> str:
    """
    Check the health of the Kubernetes connection.
    Returns status and connectivity details.
    """
    api = get_k8s_api()
    if api:
        try:
            # Quick check
            await asyncio.to_thread(api.list_node, limit=1)
            
            return json.dumps({
                "status": "healthy",
                "message": "Connected to Kubernetes Cluster",
                "mode": "in-cluster" if not os.getenv("KUBECONFIG") else "kubeconfig"
            }, separators=(",", ":"))
        except Exception as e:
             return json.dumps({
                "status": "unhealthy",
                "error": str(e),
                "message": "Client initialized but API unreachable"
            }, separators=(",", ":"))
    else:
        return json.dumps({
            "status": "unhealthy",
            "message": "Failed to initialize Kubernetes client. Retrying automatically..."
        }, separators=(",", ":"))


@mcp.tool()
async def get_pod_status(pod_name: str, namespace: str = "default") -> str:
    """Get the status of a Kubernetes pod. Returns pod phase, conditions, and container statuses,
    including when each container last started and how its previous run ended."""
    return await handle_get_pod_status(GetPodStatusParams(pod_name=pod_name, namespace=namespace))


@mcp.tool()
async def list_namespaces(limit: int = 100) -> str:
    """List namespaces in the cluster."""
    return await handle_list_namespaces(ListNamespacesParams(limit=limit))


@mcp.tool()
async def list_pods(namespace: str = None, label_selector: str = None, pod_ip: str = None, limit: int = 200) -> str:
    """List pods in the cluster. Pass pod_ip to find the pod behind a client address."""
    return await handle_list_pods(
        ListPodsParams(namespace=namespace, label_selector=label_selector, pod_ip=pod_ip, limit=limit)
    )


@mcp.tool()
async def list_services(namespace: str = None, label_selector: str = None, limit: int = 200) -> str:
    """List services in the cluster."""
    return await handle_list_services(ListServicesParams(namespace=namespace, label_selector=label_selector, limit=limit))


@mcp.tool()
async def list_deployments(namespace: str = None, limit: int = 200) -> str:
    """List deployments in the cluster."""
    return await handle_list_deployments(ListDeploymentsParams(namespace=namespace, limit=limit))


@mcp.tool()
async def list_network_policies(namespace: str = None, label_selector: str = None, limit: int = 200) -> str:
    """List Kubernetes NetworkPolicies in the cluster."""
    return await handle_list_network_policies(
        ListNetworkPoliciesParams(namespace=namespace, label_selector=label_selector, limit=limit)
    )


@mcp.tool()
async def list_events(namespace: str = None, involved_object_name: str = None, limit: int = 200) -> str:
    """List Kubernetes events, newest first.

    Pass a Deployment's name as `involved_object_name` to get the events on it,
    its ReplicaSets and its pods, including pods that are gone. Probe failures,
    image-pull errors and evictions are recorded on the pod. `scope.covers` in
    the result says which objects were searched: never report an event as absent
    for anything else, or when `truncated` is true.
    """
    return await handle_list_events(
        ListEventsParams(namespace=namespace, involved_object_name=involved_object_name, limit=limit)
    )


@mcp.tool()
async def get_service_endpoints(service_name: str, namespace: str = "default") -> str:
    """Read the endpoints behind a Kubernetes service."""
    return await handle_get_service_endpoints(
        GetServiceEndpointsParams(service_name=service_name, namespace=namespace)
    )


@mcp.tool()
async def get_pod_logs(
    pod_name: str,
    namespace: str = "default",
    container: str = None,
    tail_lines: int = 200,
    timestamps: bool = False,
) -> str:
    """Read recent logs from a Kubernetes pod."""
    return await handle_get_pod_logs(
        GetPodLogsParams(
            pod_name=pod_name,
            namespace=namespace,
            container=container,
            tail_lines=tail_lines,
            timestamps=timestamps,
        )
    )


@mcp.tool()
async def get_deployment_status(deployment_name: str, namespace: str = "default") -> str:
    """Get the status of a Kubernetes deployment."""
    return await handle_get_deployment_status(
        GetDeploymentStatusParams(deployment_name=deployment_name, namespace=namespace)
    )


@mcp.tool()
async def get_deployment_spec(
    deployment_name: str, namespace: str = "default", container: str = None
) -> str:
    """Read a deployment's DECLARED configuration: image, env vars, resource limits.

    This is the pod template stored in the Kubernetes API — what the deployment
    asks the kubelet to start. It is NOT the running process's effective
    configuration: anything set through the service's own admin API, a feature
    flag, or a config file it re-reads at runtime is invisible here. So every
    value you read is a STARTUP DEFAULT that may already have been superseded,
    and a setting you do not find is not a setting that is off. Never confirm
    or rule out live behaviour from this block — check runtime signals for that.

    Env values whose names look like credentials are redacted; Secret/ConfigMap-
    sourced entries are reported by source, never resolved.
    """
    return await handle_get_deployment_spec(
        GetDeploymentSpecParams(
            deployment_name=deployment_name, namespace=namespace, container=container
        )
    )


@mcp.tool()
async def get_rollout_history(
    deployment_name: str, namespace: str = "default", limit: int = 5
) -> str:
    """Read a deployment's rollout history: each retained revision and what it changed.

    Newest first. Each revision gives its ReplicaSet, pod-template-hash, creation
    time, images, and changes_from_previous: the image, env and resource changes
    against the revision before it. This answers what `get_deployment_spec`
    cannot: whether a suspicious value arrived with the latest rollout or was
    already there, and what a rollback would restore. Values are DECLARED pod
    template values, redacted as in `get_deployment_spec`; ConfigMap/Secret
    sourced entries are reported by source, never resolved.
    """
    return await handle_get_rollout_history(
        GetRolloutHistoryParams(
            deployment_name=deployment_name, namespace=namespace, limit=limit
        )
    )


@mcp.tool()
async def get_node_status(node_name: str = None) -> str:
    """Get the status of Kubernetes nodes."""
    return await handle_get_node_status(GetNodeStatusParams(node_name=node_name))


if __name__ == "__main__":
    logger.info("Starting FastMCP server execution...")
    
    # Try initial connection to warm up
    get_k8s_api()
    from mcp_auth import run_authenticated_sse
    run_authenticated_sse(mcp, host=host, port=port)
