"""Provisionnement de ChirpStack par son API gRPC (service à exécution unique).

Étapes, toutes idempotentes (relancer le script sur une base déjà provisionnée
ne change rien et se termine avec le code 0) :

1. remplacer le mot de passe par défaut du compte `admin` ;
2. créer l'application du TP ;
3. créer (ou mettre à jour) le profil d'objet : LoRaWAN 1.0.3, EU868, OTAA,
   classe A, codec JavaScript ;
4. créer les passerelles `gw-01` et `gw-02` ;
5. créer les objets `lora-01` à `lora-03`, nommés par leur nom court, chacun
   avec sa propre clé AppKey.

Identifiants et clés : fichier `lorawan/devices.json` du volume de secrets.
Aucune clé ni aucun mot de passe n'apparaît dans les journaux.
"""

from __future__ import annotations

import json
import os
import random
import signal
import sys
import time
from pathlib import Path

import grpc
from chirpstack_api import api, common
from google.protobuf import empty_pb2

from iotcommon.logs import setup_logging
from iotcommon.secrets import read_secret

log = setup_logging("chirpstack-init")

SERVER = os.environ.get("TP_CHIRPSTACK_API", "chirpstack:8080")
CODEC_FILE = Path(os.environ.get("TP_CODEC_FILE", Path(__file__).with_name("codec.js")))

# Compte créé par la migration initiale de la base de ChirpStack (non configurable).
ADMIN_EMAIL = "admin"
DEFAULT_ADMIN_PASSWORD = "admin"

APPLICATION_NAME = "tp-iot"
DEVICE_PROFILE_NAME = "tp-iot-classe-a"
GATEWAY_STATS_INTERVAL_S = 30


class Api:
    """Petit emballage des « stubs » gRPC : ajoute le jeton à chaque appel."""

    def __init__(self, channel: grpc.Channel):
        self.channel = channel
        self.metadata: list[tuple[str, str]] = []
        self.internal = api.InternalServiceStub(channel)
        self.users = api.UserServiceStub(channel)
        self.tenants = api.TenantServiceStub(channel)
        self.applications = api.ApplicationServiceStub(channel)
        self.profiles = api.DeviceProfileServiceStub(channel)
        self.gateways = api.GatewayServiceStub(channel)
        self.devices = api.DeviceServiceStub(channel)

    def call(self, method, request):
        return method(request, metadata=self.metadata, timeout=10)

    def login(self, password: str) -> bool:
        """Ouvre une session `admin`. Renvoie False si le mot de passe est refusé."""
        try:
            resp = self.internal.Login(api.LoginRequest(email=ADMIN_EMAIL, password=password), timeout=10)
        except grpc.RpcError as exc:
            if exc.code() in (grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.PERMISSION_DENIED):
                return False
            raise
        self.metadata = [("authorization", f"Bearer {resp.jwt}")]
        return True


def is_not_found(exc: grpc.RpcError) -> bool:
    return exc.code() == grpc.StatusCode.NOT_FOUND


# ------------------------------------------------------------------ étapes


def secure_admin_account(cs: Api) -> None:
    """Remplace le mot de passe `admin`/`admin` par celui du volume de secrets."""
    new_password = read_secret("chirpstack/admin_password")
    if cs.login(new_password):
        log.info("compte admin : mot de passe déjà personnalisé")
        return
    if not cs.login(DEFAULT_ADMIN_PASSWORD):
        raise RuntimeError("compte admin : ni le mot de passe du volume ni le mot de passe par défaut ne sont acceptés")
    profile = cs.call(cs.internal.Profile, empty_pb2.Empty())
    cs.call(cs.users.UpdatePassword, api.UpdateUserPasswordRequest(user_id=profile.user.id, password=new_password))
    # Vérification : la nouvelle session doit s'ouvrir avec le nouveau mot de passe.
    if not cs.login(new_password):
        raise RuntimeError("compte admin : le nouveau mot de passe n'est pas accepté")
    log.info("compte admin : mot de passe par défaut remplacé")


def get_tenant_id(cs: Api) -> str:
    """Identifiant du locataire par défaut (« ChirpStack »), créé par la migration."""
    resp = cs.call(cs.tenants.List, api.ListTenantsRequest(limit=100))
    for tenant in resp.result:
        if tenant.name == "ChirpStack":
            return tenant.id
    if resp.result:
        return resp.result[0].id
    raise RuntimeError("aucun locataire dans ChirpStack")


def ensure_application(cs: Api, tenant_id: str) -> str:
    resp = cs.call(cs.applications.List, api.ListApplicationsRequest(tenant_id=tenant_id, limit=100, search=APPLICATION_NAME))
    for app in resp.result:
        if app.name == APPLICATION_NAME:
            log.info("application %s : déjà présente (%s)", APPLICATION_NAME, app.id)
            return app.id
    created = cs.call(
        cs.applications.Create,
        api.CreateApplicationRequest(
            application=api.Application(
                tenant_id=tenant_id,
                name=APPLICATION_NAME,
                description="Capteurs LoRaWAN simulés du TP IoT",
            )
        ),
    )
    log.info("application %s : créée (%s)", APPLICATION_NAME, created.id)
    return created.id


def ensure_device_profile(cs: Api, tenant_id: str) -> str:
    """Crée le profil d'objet, ou le met à jour (pour suivre les changements du codec)."""
    profile = api.DeviceProfile(
        tenant_id=tenant_id,
        name=DEVICE_PROFILE_NAME,
        description="Nœud classe A, OTAA, LoRaWAN 1.0.3, EU868, mesure toutes les 30 s",
        region=common.Region.EU868,
        mac_version=common.MacVersion.LORAWAN_1_0_3,
        reg_params_revision=common.RegParamsRevision.A,
        adr_algorithm_id="default",
        supports_otaa=True,
        supports_class_b=False,
        supports_class_c=False,
        # Durée maximale attendue entre deux trames montantes (s) : sert à
        # ChirpStack pour afficher l'objet comme actif ou non.
        uplink_interval=30,
        # Pas de demande d'état périodique (DevStatusReq).
        device_status_req_interval=0,
        flush_queue_on_activate=True,
        payload_codec_runtime=api.CodecRuntime.JS,
        payload_codec_script=CODEC_FILE.read_text(encoding="utf-8"),
    )
    resp = cs.call(cs.profiles.List, api.ListDeviceProfilesRequest(tenant_id=tenant_id, limit=100, search=DEVICE_PROFILE_NAME))
    for item in resp.result:
        if item.name == DEVICE_PROFILE_NAME:
            profile.id = item.id
            cs.call(cs.profiles.Update, api.UpdateDeviceProfileRequest(device_profile=profile))
            log.info("profil d'objet %s : déjà présent, codec et réglages mis à jour (%s)", DEVICE_PROFILE_NAME, item.id)
            return item.id
    created = cs.call(cs.profiles.Create, api.CreateDeviceProfileRequest(device_profile=profile))
    log.info("profil d'objet %s : créé (%s)", DEVICE_PROFILE_NAME, created.id)
    return created.id


def ensure_gateway(cs: Api, tenant_id: str, name: str, gateway_id: str) -> None:
    try:
        cs.call(cs.gateways.Get, api.GetGatewayRequest(gateway_id=gateway_id))
        log.info("passerelle %s : déjà présente (%s)", name, gateway_id)
        return
    except grpc.RpcError as exc:
        if not is_not_found(exc):
            raise
    cs.call(
        cs.gateways.Create,
        api.CreateGatewayRequest(
            gateway=api.Gateway(
                gateway_id=gateway_id,
                name=name,
                description="Passerelle LoRaWAN simulée (protocole UDP Semtech)",
                tenant_id=tenant_id,
                # Doit correspondre à la période des statistiques envoyées par
                # le simulateur, sinon la passerelle apparaît hors ligne.
                stats_interval=GATEWAY_STATS_INTERVAL_S,
            )
        ),
    )
    log.info("passerelle %s : créée (%s)", name, gateway_id)


def ensure_device(cs: Api, application_id: str, profile_id: str, join_eui: str, dev: dict) -> None:
    name, dev_eui, app_key = dev["name"], dev["dev_eui"].lower(), dev["app_key"].lower()
    wanted = api.Device(
        dev_eui=dev_eui,
        name=name,  # nom court : l'ingestion retrouve le nœud par deviceInfo.deviceName
        description="Nœud LoRaWAN simulé, classe A",
        application_id=application_id,
        device_profile_id=profile_id,
        join_eui=join_eui,
    )
    try:
        current = cs.call(cs.devices.Get, api.GetDeviceRequest(dev_eui=dev_eui)).device
        if (current.name, current.application_id, current.device_profile_id, current.join_eui) != (
            wanted.name, wanted.application_id, wanted.device_profile_id, wanted.join_eui
        ):
            cs.call(cs.devices.Update, api.UpdateDeviceRequest(device=wanted))
            log.info("objet %s : mis à jour (%s)", name, dev_eui)
        else:
            log.info("objet %s : déjà présent (%s)", name, dev_eui)
    except grpc.RpcError as exc:
        if not is_not_found(exc):
            raise
        cs.call(cs.devices.Create, api.CreateDeviceRequest(device=wanted))
        log.info("objet %s : créé (%s)", name, dev_eui)

    # Clés OTAA. En LoRaWAN 1.0.x, ChirpStack attend l'AppKey dans le champ
    # nwk_key (le champ app_key ne sert qu'en LoRaWAN 1.1).
    keys = api.DeviceKeys(dev_eui=dev_eui, nwk_key=app_key)
    try:
        current_keys = cs.call(cs.devices.GetKeys, api.GetDeviceKeysRequest(dev_eui=dev_eui)).device_keys
        if current_keys.nwk_key.lower() != app_key:
            cs.call(cs.devices.UpdateKeys, api.UpdateDeviceKeysRequest(device_keys=keys))
            log.info("objet %s : clé AppKey mise à jour", name)
    except grpc.RpcError as exc:
        if not is_not_found(exc):
            raise
        cs.call(cs.devices.CreateKeys, api.CreateDeviceKeysRequest(device_keys=keys))
        log.info("objet %s : clé AppKey enregistrée", name)


# ------------------------------------------------------------------ programme


def provision(cs: Api) -> None:
    inventory = json.loads(read_secret("lorawan/devices.json"))
    secure_admin_account(cs)
    tenant_id = get_tenant_id(cs)
    application_id = ensure_application(cs, tenant_id)
    profile_id = ensure_device_profile(cs, tenant_id)
    for gw in inventory["gateways"]:
        ensure_gateway(cs, tenant_id, gw["name"], gw["gateway_id"].lower())
    for dev in inventory["devices"]:
        ensure_device(cs, application_id, profile_id, inventory["join_eui"].lower(), dev)
    log.info(
        "provisionnement terminé : application %s, %d passerelles, %d objets",
        application_id, len(inventory["gateways"]), len(inventory["devices"]),
    )


def main() -> int:
    # Arrêt propre sur SIGTERM (docker compose stop) pendant l'attente.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

    delay = 1.0
    while True:
        try:
            with grpc.insecure_channel(SERVER) as channel:
                grpc.channel_ready_future(channel).result(timeout=10)
                provision(Api(channel))
            return 0
        except (grpc.RpcError, grpc.FutureTimeoutError) as exc:
            # ChirpStack pas encore prêt (démarrage, migrations) : on réessaie sans fin.
            detail = exc.code().name if isinstance(exc, grpc.RpcError) else "délai dépassé"
            log.warning("API de ChirpStack indisponible (%s), nouvel essai dans %.0f s", detail, delay)
        time.sleep(delay + random.uniform(0, 1))
        delay = min(delay * 2, 30.0)


if __name__ == "__main__":
    sys.exit(main())
