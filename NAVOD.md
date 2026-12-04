# RAG chatbot v uzavřené VNET – návod krok za krokem

Návod k nasazení infrastruktury pro hackathon tak, aby splnila podmínky bezpečnosti:

- služby **nejsou přístupné z internetu**, běží v uzavřené VNET a komunikují přes **private endpointy**,
- jediná veřejná služba je **webová aplikace**, chráněná **přihlášením přes Entra ID**,
- vše je v **Sweden Central**,
- vše v **jedné resource group** pro tento use case (ostatní RG v subscription slouží jiným use casům).

---

## 0. Co je v balíčku

```
deploy.ps1                    # orchestrace: kontroly → app registrace → Bicep → redirect URI
infra/
  main.bicep                  # hlavní šablona, vše do jedné RG
  modules/
    network.bicep             # VNET, subnety, NSG, Private DNS zóny
    privateEndpoint.bicep     # znovupoužitelný private endpoint + DNS záznam
    identity.bicep            # managed identity pro aplikaci
    monitoring.bicep          # Log Analytics + Application Insights
    ai.bicep                  # Azure OpenAI, AI Search, Storage, Key Vault (+ PE, RBAC, diagnostika, IP allowlist)
    app.bicep                 # ACR Premium (+ PE), Container Apps Environment ve VNET, web, (API), env pro přihlášení
    cosmos.bicep              # Cosmos DB for NoSQL (serverless) – historie konverzací (+ PE)
deploy-app.ps1                # build image na notebooku → push do ACR → update Container App
rag.ps1                       # skripty aplikace (ask, ingest, eval…) z notebooku
```

Jump box ani Azure Bastion se nenasazují. Build image a skripty běží **z notebooku**, jehož veřejná IP je v **IP allowlistu** služeb (viz 4.8).

### Architektura

```
                       Internet
                          │  HTTPS
                          ▼
              ┌──────────────────────────┐
              │  Entra ID přihlášení     │  (MSAL – přímo v aplikaci)
              └────────────┬─────────────┘
 ┌─────────────────────────┼──────── VNET 10.96.43.0/24 (Sweden Central) ────────────────┐
 │                         ▼                                                             │
 │  snet-aca 10.96.43.0/26 ┌───────────────────────────────────────────┐                 │
 │  (delegace Microsoft.   │ Container Apps Environment (workload prof)│                 │
 │   App/environments)     │  ca-…-web  (external ingress)  ──────┐    │                 │
 │                         │  ca-…-api  (internal ingress, volit.)│    │                 │
 │                         └──────────────────────────────────────┼────┘                 │
 │                                   managed identity (Entra ID)  │ privátní IP          │
 │  snet-pe 10.96.43.128/26          ▼                            ▼                      │
 │   ┌─────────┐ ┌─────────┐ ┌──────────┐ ┌──────────┐ ┌─────────┐                       │
 │   │PE OpenAI│ │PE Search│ │PE Blob   │ │PE KeyVlt │ │PE ACR   │  ◄── Private DNS zóny │
 │   └────┬────┘ └────┬────┘ └────┬─────┘ └────┬─────┘ └────┬────┘      (privatelink.*)  │
 └───────┼──────────┼──────────┼────────────┼────────────┼───────────────────────────────┘
         ▼          ▼          ▼            ▼            ▼
    Azure OpenAI  AI Search  Storage     Key Vault     ACR Premium      (+ Cosmos DB)
    (public access DISABLED nebo jen IP allowlist; local auth/klíče VYPNUTÉ – jen Entra ID RBAC)
         ▲
         │  HTTPS jen z IP v allowlistu (-AllowMyIp / -ServiceAllowedIpRanges)
    Notebook vývojáře: deploy-app.ps1 (push image), rag.ps1 (ingest, eval…)
```

### Co vznikne v resource group (např. `rg-lp-rag`)

| Vrstva | Zdroje |
|---|---|
| Síť | VNET, 2 subnety (+ rezervy), NSG, 7 Private DNS zón |
| AI | Azure OpenAI (+ nasazení modelů), AI Search Basic, Storage, Key Vault, Cosmos DB (serverless, `deployCosmos`), jejich private endpointy |
| Aplikace | Managed identity, ACR Premium (+ PE), Log Analytics, App Insights, Container Apps Environment, Container Apps |

> Container Apps si navíc samy založí **managed resource group** (`ME_…`) s veřejnou IP a load balancerem. To je normální a spravuje ji Azure.

---

## 1. Předpoklady – co musí zařídit Ondřej / správce tenantu

Bez tohoto skript neprojde:

| # | Co | Proč |
|---|---|---|
| 1 | Subscription + 1 RG pro tento use case (např. `rg-lp-rag`) ve **Sweden Central** | Skript RG nezakládá, nepotřebuje oprávnění na subscription. ✅ Jde o **novou samostatnou subscription**. RG založil a povinnými tagy otagoval správce. |
| 2 | Pro Tomáše, Markétu a Ondřeje roli **Owner** na této RG (nebo **Contributor** + **Role Based Access Control Administrator**) | Skript přiřazuje role managed identitám. Samotný Contributor to neumí. ✅ Tomáš a Markéta mají **Owner na subscription**, ale nesmí přiřazovat role Owner, RBAC Administrator a User Access Administrator. Bicep přiřazuje jen datové role (Cognitive Services OpenAI User/Contributor, Search Index Data Contributor, Search Service Contributor, Storage Blob Data Contributor, Key Vault Secrets User/Officer, AcrPull/AcrPush, Cosmos DB Built-in Data Contributor), takže to nasazení neblokuje. |
| 3 | Registrace resource providerů: `Microsoft.App`, `Microsoft.CognitiveServices`, `Microsoft.Search`, `Microsoft.Storage`, `Microsoft.ContainerRegistry`, `Microsoft.KeyVault`, `Microsoft.Network`, `Microsoft.OperationalInsights`, `Microsoft.Insights`, `Microsoft.ManagedIdentity`, `Microsoft.DocumentDB`, `Microsoft.ContainerService` (Container Apps ve vlastní VNET – bez něj environment uvízne ve stavu „Waiting“) | Registrace je na úrovni subscription. ✅ `Microsoft.ContainerService` správce už zaregistroval. |
| 4 | **App registrace** v Entra ID: buď vám dá roli *Application Developer*, nebo ji vytvoří sám a pošle vám Client ID + secret | Kvůli přihlášení přes Entra ID. |
| 5 | **Entra skupina** vývojářů (Object ID) | Dostane datové role na OpenAI, Search, Storage, ACR a KV. |
| 6 | **Kvóta** pro zvolené modely ve Sweden Central (Standard) | Bez kvóty nasazení modelu selže. |
| 7 | Odsouhlasený **adresní rozsah VNET**, pokud se má později peerovat do landing zone | ✅ Síťaři přidělili `10.96.43.0/24` (nastaveno jako výchozí v `deploy.ps1`). |
| 8 | Kontrola **Azure Policy** (povolené SKU, regiony, tagy, zákaz `privatelink.*` zón) | Policy landing zone mohou blokovat deployment. Viz kapitola 9. ✅ Policy jsou na úrovni subscription a dají se v případě potřeby upravit. Vynucuje se jen: povinné tagy na RG (RG už otagovaná) a omezení velikostí VM na běžné SKU (nás se netýká, žádné VM nenasazujeme). |
| 9 | Veřejné IP notebooků, ze kterých se poběží skripty a build image | Jdou do IP allowlistu služeb (`-AllowMyIp` / `-ServiceAllowedIpRanges`), viz 4.8. |
| 10 | Otevřené otázky na síťaře: **peering do hubu**, **centrální Private DNS zóny**, **egress přes firewall (UDR)** | Zatím bez odpovědi. Pro hackathon nevadí, pro produkci viz kapitola 9. |

📖 Role a RBAC:
- https://learn.microsoft.com/azure/role-based-access-control/built-in-roles
- Resource providery: https://learn.microsoft.com/azure/azure-resource-manager/management/resource-providers-and-types

---

## 2. Příprava na vašem počítači

```powershell
# Azure CLI (min. 2.60) + Bicep
az version
az bicep upgrade

# přihlášení do správného tenantu
az login --tenant <TENANT_ID>
az account set --subscription <SUBSCRIPTION_ID>

# pro build image (deploy-app.ps1): Docker Desktop
docker version
# pro skripty aplikace (rag.ps1): Python 3.11+ a závislosti
python --version
python -m pip install -r rag-app/requirements.txt
```

Ověřte dostupné modely a kvótu ve Sweden Central:

```powershell
az cognitiveservices model list -l swedencentral --query "[?model.name=='gpt-5.1' || model.name=='text-embedding-3-large'].{name:model.name, version:model.version, skus:model.skus[].name}" -o table
az cognitiveservices usage list -l swedencentral -o table
```

> **Datová rezidence:** v šabloně je typ nasazení `Standard`, data se tedy zpracovávají jen ve Sweden Central. `DataZoneStandard` znamená zpracování v rámci EU. **`GlobalStandard` nepoužívejte**, data by mohla jít mimo EU.
> Pokud chcete jiný model (např. novější `gpt-5.x` jen jako DataZone), upravte parametry `chatModelName`, `chatModelVersion` a `chatDeploymentType` v [main.bicep](infra/main.bicep).

📖 Modely a regiony: https://learn.microsoft.com/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure-region-availability
📖 Typy nasazení: https://learn.microsoft.com/azure/ai-foundry/openai/how-to/deployment-types

---

## 3. Nasazení

### 3.1 Náhled (what-if), nic se nevytváří

```powershell
./deploy.ps1 -SubscriptionId <SUB_ID> -Prefix lp-rag `
  -ResourceGroup rg-lp-rag `
  -WhatIf
```

### 3.2 Ostré nasazení

```powershell
./deploy.ps1 -SubscriptionId <SUB_ID> -Prefix lp-rag `
  -ResourceGroup rg-lp-rag `
  -DevGroupObjectId <OBJECT_ID_SKUPINY> `
  -AllowMyIp
```

Užitečné přepínače:

| Parametr | Význam |
|---|---|
| `-EntraClientId <id>` | Použije existující app registraci. Secret dejte do `$env:ENTRA_CLIENT_SECRET`. |
| `-AllowMyIp` | Zjistí veřejnou IP tohoto notebooku (api.ipify.org) a přidá ji jako `/32` do allowlistu služeb. |
| `-ServiceAllowedIpRanges 'a.b.c.d/32','e.f.g.h/32'` | IP allowlist služeb (OpenAI, Search, Storage, Key Vault, Cosmos DB, ACR) pro skripty a build z notebooků. Prázdný = služby jen přes private endpointy. **Každé spuštění nastaví allowlist přesně podle parametrů – bez nich se dříve povolené IP odeberou.** |
| `-DeployApi` | Nasadí i interní backend (`ingress: internal`). |
| `-AllowedIpRanges 'x.x.x.x/32'` | Web pustí jen z firemních IP (navíc k Entra ID). |
| `-VnetAddressPrefix …` atd. | Přepíše síťové rozsahy. |

Deployment trvá zhruba **15–30 minut**. Nejpomalejší je Container Apps Environment a AI Search.

Co skript dělá:
1. ověří subscription, RG, resource providery a vypíše kvótu,
2. sestaví IP allowlist služeb (`-AllowMyIp`, `-ServiceAllowedIpRanges`),
3. vytvoří app registraci (ID tokeny, `api://<clientId>`, service principal, secret),
4. spustí Bicep deployment (parametry předává přes dočasný soubor, ne v příkazové řádce),
5. doplní do app registrace redirect URI `https://<web-fqdn>/auth/callback`,
6. vypíše adresy a další kroky.

---

## 4. Co se nastavuje a proč (VNET do detailu)

### 4.1 VNET a subnety – [network.bicep](infra/modules/network.bicep)

| Subnet | Rozsah | Nastavení | Proč |
|---|---|---|---|
| `snet-aca` | `10.96.43.0/26` | delegace `Microsoft.App/environments`, NSG | Container Apps (workload profiles) potřebují vlastní delegovaný subnet, minimálně **/27**. **Velikost nejde později změnit.** /26 (64 adres) na hackathon stačí. |
| `snet-pe` | `10.96.43.128/26` | bez delegace, `privateEndpointNetworkPolicies: Enabled`, NSG | Sem jdou síťové karty private endpointů. NSG díky policy platí i pro PE. |
| rezerva | `10.96.43.64/26` | – | Nezakládá se. Rezerva např. pro Application Gateway (WAF) před internal Container Apps environmentem (produkční ingress). |
| rezerva | `10.96.43.192/26` | – | Volné pro budoucí potřeby. |

Rozsahy se nesmí překrývat s `169.254.0.0/16`, `172.30.0.0/16`, `172.31.0.0/16`, `192.0.2.0/24` ani `100.100.0.0/17` (rezervované pro Container Apps).

📖 https://learn.microsoft.com/azure/container-apps/custom-virtual-networks
📖 https://learn.microsoft.com/azure/virtual-network/virtual-network-vnet-plan-design-arm

### 4.2 Private endpointy – [privateEndpoint.bicep](infra/modules/privateEndpoint.bicep)

Private endpoint je síťová karta ve vaší VNET s privátní IP (např. `10.96.43.133`), která „zastupuje“ PaaS službu. Provoz jde po páteři Microsoftu, ne přes internet.

| Služba | `groupId` (sub-resource) | Private DNS zóna |
|---|---|---|
| Azure OpenAI | `account` | `privatelink.openai.azure.com` (+ `privatelink.cognitiveservices.azure.com`) |
| AI Search | `searchService` | `privatelink.search.windows.net` |
| Storage (blob) | `blob` | `privatelink.blob.core.windows.net` |
| Key Vault | `vault` | `privatelink.vaultcore.azure.net` |
| Container Registry | `registry` | `privatelink.azurecr.io` |

Na každé službě je navíc `publicNetworkAccess: Disabled`, takže veřejný endpoint vrací 403, nebo se vůbec nepřipojí. Výjimka: s neprázdným IP allowlistem (4.8) je `publicNetworkAccess: Enabled` + výchozí akce Deny a pustí se jen IP z allowlistu („Selected networks“). ACR je kvůli push z pipeline a z `deploy-app.ps1` vždy v režimu „Selected networks“.

📖 https://learn.microsoft.com/azure/private-link/private-endpoint-overview
📖 https://learn.microsoft.com/azure/ai-foundry/openai/how-to/network
📖 https://learn.microsoft.com/azure/search/service-create-private-endpoint
📖 https://learn.microsoft.com/azure/storage/common/storage-private-endpoints
📖 https://learn.microsoft.com/azure/key-vault/general/private-link-service
📖 https://learn.microsoft.com/azure/container-registry/container-registry-private-endpoints

### 4.3 Private DNS – nejčastější zdroj problémů

Aplikace volá stále stejnou adresu, např. `https://oai-lp-rag-abc123.openai.azure.com`. Uvnitř VNET se ale díky Private DNS zóně přeloží na privátní IP:

```
oai-lp-rag-abc123.openai.azure.com
  → CNAME oai-lp-rag-abc123.privatelink.openai.azure.com
  → A     10.96.43.132     (záznam vytvořil privateDnsZoneGroup)
```

Aby to fungovalo, musí platit tři věci, a šablona je zajišťuje:
1. Zóna `privatelink.*` existuje.
2. Zóna je **nalinkovaná na VNET** (`virtualNetworkLinks`).
3. Private endpoint má **DNS zone group**, který A záznam vytvoří a udržuje.

📖 https://learn.microsoft.com/azure/private-link/private-endpoint-dns
📖 https://learn.microsoft.com/azure/private-link/private-endpoint-dns-integration

### 4.4 Container Apps ve VNET – [app.bicep](infra/modules/app.bicep)

- **Workload profiles environment** s `vnetConfiguration.infrastructureSubnetId = snet-aca`. Díky tomu kontejnery překládají DNS přes privátní zóny a dosáhnou na private endpointy.
- `internal: false`: environment má veřejnou IP, ale **ven je publikovaný jen web** (`ingress.external: true`).
- Volitelné API má `ingress.external: false`, takže je dostupné jen z jiných aplikací v environmentu (`http://ca-…-api`).
- U externího workload-profile environmentu jde příchozí provoz z internetu přes veřejnou IP v managed RG, ne přes subnet. NSG ho proto neomezí. Omezit ho jde Entra ID přihlášením (vždy) a volitelně `ipSecurityRestrictions` (`-AllowedIpRanges`).
- Image se stahuje z **privátního ACR** přes managed identity (role `AcrPull`), žádné heslo.

Varianta pro produkci, kterou bude chtít landing zone: **internal environment** + Application Gateway (WAF) nebo Front Door Premium s Private Link. Pro hackathon je to zbytečný náklad.

📖 https://learn.microsoft.com/azure/container-apps/networking
📖 https://learn.microsoft.com/azure/container-apps/firewall-integration
📖 https://learn.microsoft.com/azure/container-apps/managed-identity-image-pull
📖 https://learn.microsoft.com/azure/container-apps/ingress-overview
📖 https://learn.microsoft.com/azure/container-apps/ip-restrictions
📖 Produkční varianta: https://learn.microsoft.com/azure/container-apps/front-door-custom-virtual-network-private-link

### 4.5 NSG

| NSG | Pravidla |
|---|---|
| `nsg-…-aca` | Povolí sondy Azure Load Balanceru (30000–32767) a HTTP(S) z VNET (80, 443, 31080, 31443), dle dokumentace Container Apps. |
| `nsg-…-pe` | Povolí jen 443 z VNET, ostatní inbound zakáže. |

📖 https://learn.microsoft.com/azure/virtual-network/network-security-groups-overview

### 4.6 Identita a přístupy (žádné klíče)

- OpenAI `disableLocalAuth: true`, Search `disableLocalAuth: true`, Storage `allowSharedKeyAccess: false`, ACR `adminUserEnabled: false`. **API klíče neexistují**, vše jde přes Entra ID.
- Aplikace používá **user-assigned managed identity** `id-…-app`. V kódu stačí `DefaultAzureCredential()`, proměnná `AZURE_CLIENT_ID` je nastavená.

| Kdo | Služba | Role |
|---|---|---|
| `id-…-app` (web/API) | OpenAI | Cognitive Services OpenAI User |
| | AI Search | Search Index Data Contributor + Search Service Contributor (správa indexů) |
| | Storage | Storage Blob Data Contributor |
| | Key Vault | Key Vault Secrets User |
| | ACR | AcrPull |
| Skupina vývojářů | totéž + OpenAI Contributor, KV Secrets Officer, AcrPush | Skripty z notebooku (`rag.ps1`, `deploy-app.ps1`) běží pod vaším `az login` účtem. |

📖 https://learn.microsoft.com/azure/ai-foundry/openai/how-to/managed-identity
📖 https://learn.microsoft.com/azure/search/search-security-rbac
📖 https://learn.microsoft.com/azure/storage/blobs/authorize-access-azure-active-directory
📖 https://learn.microsoft.com/azure/container-apps/managed-identity

### 4.7 Přihlášení přes Entra ID (MSAL v aplikaci)

Přihlášení dělá **aplikace sama** knihovnou MSAL (OpenID Connect, authorization code flow s PKCE). Easy Auth
Container Apps je vypnutý (Bicep ho nastaví na `enabled: false`). Nepřihlášený uživatel je přesměrován na
`/auth/login` → login Microsoftu → `/auth/callback`; vše přesměrováním ve stejném okně, bez vyskakovacích oken.

Konfigurace jsou env proměnné Container App, hodnoty jako odkazy na Key Vault (čte je managed identita aplikace):

| Env | Key Vault secret (příklad) |
|---|---|
| `SSO_CLIENT_ID` | `AgentNorma-rag-app-sso-app-id` |
| `SSO_TENANT_ID` | `AgentNorma-rag-app-sso-tenant-id` |
| `SSO_CLIENT_SECRET` | `AgentNorma-rag-app-sso-secret` |
| `AUTH_MODE` = `entra`, `AUTH_ADMIN`, `AUTH_USER` | hodnoty (nebo KV) |

```powershell
./deploy.ps1 ... -EntraClientIdKvName AgentNorma-rag-app-sso-app-id -EntraTenantIdKvName AgentNorma-rag-app-sso-tenant-id -EntraClientSecretKvName AgentNorma-rag-app-sso-secret
```

V app registraci musí být (platforma **Web**) redirect URI `https://<fqdn>/auth/callback`
(`deploy.ps1` ji doplní, pokud na to máte oprávnění). „Odhlásit“ odhlásí jen z aplikace, účet Microsoft zůstane
přihlášený. Odhlášení i z účtu Microsoft: env `SSO_LOGOUT=microsoft` a další redirect URI `https://<fqdn>/auth/odhlaseno`.

Doporučení: omezit přístup jen na konkrétní lidi/skupinu:

```powershell
az ad sp update --id <CLIENT_ID> --set appRoleAssignmentRequired=true
# Entra ID → Enterprise applications → <app> → Users and groups → Add → skupina hackathonu
```

Role v aplikaci (**Admin** vše, **Uživatel** bez změn indexu) se berou z claimů `roles` / `groups` ID tokenu,
podrobnosti a všechny proměnné v [rag-app/README.md – Přihlášení a role](rag-app/README.md#přihlášení-a-role).
`/api/health` je bez přihlášení.

📖 https://learn.microsoft.com/entra/msal/python/
📖 https://learn.microsoft.com/entra/identity-platform/v2-oauth2-auth-code-flow
📖 https://learn.microsoft.com/azure/container-apps/manage-secrets (odkazy na Key Vault)
📖 https://learn.microsoft.com/entra/identity-platform/howto-restrict-your-app-to-a-set-of-users

### 4.8 Přístup pro vývojáře z notebooku (IP allowlist)

Aby šlo z notebooku nahrát image do ACR, indexovat dokumenty a spouštět skripty, mají služby **IP allowlist** (Bicep parametr `serviceAllowedIpRanges`):

- **Prázdný allowlist:** OpenAI, AI Search, Storage, Key Vault a Cosmos DB mají `publicNetworkAccess: Disabled`, jsou dostupné jen přes private endpointy (tj. jen z aplikace).
- **Neprázdný allowlist:** `publicNetworkAccess: Enabled` + výchozí akce **Deny** + povolené jen uvedené IP („Selected networks“). Klíče jsou stále vypnuté, potřeba je Entra ID token s datovou rolí.
- **ACR** je vždy „Selected networks“ (allowlist + Deny). `deploy-app.ps1` i DevOps pipeline si při push dočasně přidají svou IP a po push ji zase odeberou. Aplikace stahuje image přes private endpoint.

Nastavení přes `deploy.ps1`: `-AllowMyIp` (IP tohoto notebooku) nebo `-ServiceAllowedIpRanges 'a.b.c.d/32',…` (IP všech účastníků). **Pozor:** každé spuštění `deploy.ps1` nastaví allowlist přesně podle zadaných parametrů – spuštění bez nich dříve povolené IP odebere.

Z povoleného notebooku pak:
- `./deploy-app.ps1 -SubscriptionId <guid> -ResourceGroup rg-lp-rag` – build image lokálně (Docker Desktop), push do ACR, update Container App (kapitola 6),
- `./rag.ps1 -ResourceGroup rg-lp-rag <příkaz>` – skripty aplikace (`ask`, `ingest`, `eval`…) pod vaším `az login` účtem (role skupiny vývojářů), viz [rag-app/README.md](rag-app/README.md).

Skripty může spouštět každý účastník ze svého notebooku, pokud má jeho IP v allowlistu (žádné omezení „jedno spojení naráz“).

Alternativy pro produkci (zeptejte se Ondřeje): přístup přes firemní síť / VPN s peeringem do hubu, P2S VPN Gateway, self-hosted agent ve VNET.

📖 https://learn.microsoft.com/azure/ai-services/cognitive-services-virtual-networks
📖 https://learn.microsoft.com/azure/search/service-configure-firewall
📖 https://learn.microsoft.com/azure/container-registry/container-registry-access-selected-networks

---

## 5. Po nasazení – ověření, že podmínky platí

### 5.1 Z notebooku (zvenku) musí VŠE kromě webu selhat – pokud IP není v allowlistu

```powershell
# web → přesměruje na login.microsoftonline.com (302)
curl.exe -sI https://<web-fqdn> | Select-String "HTTP|Location"

# DNS z notebooku vrací VEŘEJNOU IP (privátní zóny vidí jen VNET) – to je správně
nslookup <openai>.openai.azure.com

# služby z IP mimo allowlist → 403 "public access disabled" / "not allowed" nebo odmítnuté spojení
curl.exe -s https://<openai>.openai.azure.com/openai/models?api-version=2024-10-21
curl.exe -s https://<search>.search.windows.net/indexes?api-version=2024-07-01
```

Z notebooku, jehož IP **je** v allowlistu, služby odpoví (s Entra ID tokenem), např. `./rag.ps1 -ResourceGroup rg-lp-rag stats`. Z jiné IP (např. mobilní hotspot) musí stejný příkaz skončit 403.

### 5.2 Uvnitř VNET musí vše jít přes privátní IP – ověří hello kontejner

Do VNET se člověk přímo nepřipojí, `nslookup` uvnitř sítě proto nespustíte ručně. Ověření dělá **hello-world kontejner** v Container Apps: překládá jména služeb (musí vracet `10.96.43.128–191` přes `*.privatelink.*`) a volá OpenAI, Search, Storage a Key Vault managed identitou. Postup viz [hello/README.md](hello/README.md):

```powershell
./deploy-app.ps1 -SubscriptionId <SUB_ID> -ResourceGroup rg-lp-rag -AppDir ./hello -ImageName hello
# pak https://<web-fqdn> (tabulka testů) nebo https://<web-fqdn>/api/checks (JSON)
```

> RBAC role se projevují s **několikaminutovým zpožděním**. 401/403 hned po nasazení je normální, zkuste to za 5–10 minut.

---

## 6. Nasazení vlastní aplikace

> **Doporučení:** nejdřív projděte zkušební nasazení s hello-world kontejnerem, který otestuje všechny private endpointy, DNS i přihlášení. Viz [hello/README.md](hello/README.md).

Z notebooku (Docker Desktop, `az login`, role AcrPush přes skupinu vývojářů):

```powershell
./deploy-app.ps1 -SubscriptionId <SUB_ID> -ResourceGroup rg-lp-rag
# hello world:
./deploy-app.ps1 -SubscriptionId <SUB_ID> -ResourceGroup rg-lp-rag -AppDir ./hello -ImageName hello
```

Skript udělá totéž co DevOps pipeline: `docker build` lokálně → dočasně přidá veřejnou IP notebooku do pravidel ACR → `az acr login` (váš Entra účet) + `docker push`, opakuje, dokud se pravidlo neprojeví (~1 min) → pravidlo vždy odebere (pokud IP nebyla v allowlistu natrvalo) → `az containerapp update` na novou image. Container App si image stáhne přes private endpoint.

Nahrání dokumentů pro RAG (IP notebooku musí být v allowlistu, `-AllowMyIp`):

```powershell
./rag.ps1 -ResourceGroup rg-lp-rag ingest C:\data --doc-type smernice
# nebo jen do Blob Storage:
az storage blob upload-batch --account-name <storage> -d documents -s ./data --auth-mode login
```

Aplikace má k dispozici tyto proměnné prostředí:
`AZURE_CLIENT_ID`, `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_CHAT_DEPLOYMENT`, `AZURE_OPENAI_EMBEDDING_DEPLOYMENT`, `AZURE_SEARCH_ENDPOINT`, `AZURE_STORAGE_BLOB_ENDPOINT`, `AZURE_KEY_VAULT_URI`, `APPLICATIONINSIGHTS_CONNECTION_STRING`.

> **Indexování:** dokumenty embedujte a nahrávejte do indexu **z aplikace nebo skriptu** (push model). Indexer v AI Search by za privátní sítí potřeboval *shared private link* nebo trusted service. Pro Basic tier a hackathon je push jednodušší.
> 📖 https://learn.microsoft.com/azure/search/search-what-is-data-import
> 📖 https://learn.microsoft.com/azure/search/search-indexer-howto-access-private

Pro jednodušší deploy lze Bicep použít znovu se změněnou image:
`az deployment group create … -p webImage=<acr>.azurecr.io/web:2` (nebo jen `az containerapp update`).

---

## 7. Odhad nákladů (USD/měsíc, ceníkové ceny)

| Položka | ~USD/měs |
|---|---|
| AI Search Basic | ~75 |
| ACR Premium | ~50 |
| Private endpointy 6× (~7,3, vč. Cosmos DB) | ~44 |
| Container Apps (consumption, min. 1 replika) | ~15–40 |
| Log Analytics + App Insights | ~10–30 |
| Storage, Key Vault, DNS zóny, Cosmos DB serverless | ~5–10 |
| Azure OpenAI (spotřeba) | ~20–150 |
| **Celkem** | **~220–400** |

Za hackathon se platí poměrně podle dnů. Nastavte **budget alert**:

```powershell
az consumption budget create --budget-name hackathon --amount 500 --time-grain Monthly `
  --start-date 2026-12-01 --end-date 2027-03-01 --resource-group rg-lp-rag --category Cost
```

📖 https://learn.microsoft.com/azure/cost-management-billing/costs/tutorial-acm-create-budgets
📖 https://azure.microsoft.com/pricing/calculator/

---

## 8. Troubleshooting

| Příznak | Příčina / řešení |
|---|---|
| `AuthorizationFailed` při role assignment | Chybí Owner / RBAC Administrator na RG. |
| `InsufficientQuota` u deploymentu modelu | Snižte `chatCapacity` nebo požádejte o kvótu. |
| `ManagedEnvironmentSubnetDelegationError` / subnet příliš malý | Subnet musí být delegovaný a min. /27. Pozor, nejde měnit, je potřeba smazat a znovu vytvořit CAE. |
| Aplikace dostává 403 „Public access is disabled“ | DNS nevrací privátní IP. Zkontrolujte link zóny na VNET a A záznam (test DNS v hello kontejneru, `/api/checks`). |
| Skript z notebooku (`rag.ps1`, `az storage …`) dostává 403 | IP notebooku není v allowlistu (změnila se, nebo poslední `deploy.ps1` běžel bez `-AllowMyIp` / `-ServiceAllowedIpRanges`). Spusťte `deploy.ps1` znovu se všemi IP. Pravidla se projeví do pár minut. |
| Aplikace dostává 401/403 hned po nasazení | Propagace RBAC, počkejte 5–10 min. |
| Container App nestáhne image (`UNAUTHORIZED`) | Chybí AcrPull pro `id-…-app`, nebo není správně `registries[].identity`. |
| `deploy-app.ps1`: push do ACR selže (`denied` / `client with IP … is not allowed`) | Pravidlo ACR se ještě neprojevilo (skript opakuje ~4 min), chybí role AcrPush (skupina vývojářů), nebo ACR nemá „Selected networks“ – spusťte znovu `deploy.ps1`. Neběží-li Docker Desktop, skript skončí hned. |
| Po přihlášení `AADSTS50011` (redirect URI) | V app registraci (platforma Web) chybí `https://<fqdn>/auth/callback`. |
| Deployment blokuje Policy | Viz kapitola 9 a výpis policy u Ondřeje. |
| Soft-deleted Key Vault/OpenAI se stejným názvem | `az keyvault purge` / `az cognitiveservices account purge`, nebo změňte prefix. |

📖 https://learn.microsoft.com/azure/container-apps/troubleshooting
📖 https://learn.microsoft.com/troubleshoot/azure/private-link/troubleshoot-private-endpoint-connectivity-problems
📖 https://learn.microsoft.com/troubleshoot/azure/private-link/troubleshoot-private-endpoint-dns-resolution

---

## 9. Přechod do produkční landing zone (pro Ondřeje)

V landing zone se to typicky liší takto:

1. **Private DNS zóny jsou centrální** (v hub / connectivity subscription). Workload je nezakládá, policy to obvykle **zakazuje** (Deny na zóny `privatelink.*`). DNS záznamy vytváří policy `DeployIfNotExists`.
   → V Bicepu se odstraní zóny a `privateDnsZoneGroups` z [network.bicep](infra/modules/network.bicep) a [privateEndpoint.bicep](infra/modules/privateEndpoint.bicep), private endpointy zůstanou.
2. **VNET je spoke** peerovaný na hub. Egress jde přes Azure Firewall (UDR), takže je potřeba povolit FQDN pro Container Apps (MCR, Entra login atd.).
3. **Vstup z internetu** jde přes Application Gateway WAF nebo Front Door Premium, Container Apps Environment je `internal: true`.
4. Přístup vývojářů jde přes firemní síť nebo VPN. IP allowlist na službách (`serviceAllowedIpRanges`) se vyprázdní, služby budou jen `publicNetworkAccess: Disabled`.

Stav u zákazníka (odpovědi správce): jde o **novou samostatnou subscription**, policy jsou na její úrovni a dají se upravit. Vynucují se jen povinné tagy na RG a povolené velikosti VM (nás se netýká, žádné VM nenasazujeme). Owner na subscription nesmí přiřazovat role Owner, RBAC Administrator a User Access Administrator – Bicep přiřazuje jen datové role, takže to nevadí. **Otevřené otázky na síťaře:** peering do hubu, centrální Private DNS zóny (bod 1) a egress přes firewall s UDR (bod 2).

📖 https://learn.microsoft.com/azure/cloud-adoption-framework/ready/azure-best-practices/private-link-and-dns-integration-at-scale
📖 https://learn.microsoft.com/azure/cloud-adoption-framework/scenarios/app-platform/container-apps/landing-zone-accelerator
📖 https://learn.microsoft.com/azure/container-apps/user-defined-routes
📖 Referenční architektura RAG: https://learn.microsoft.com/azure/architecture/ai-ml/architecture/baseline-openai-e2e-chat

---

## 10. Úklid po hackathonu

```powershell
# smaže zdroje, RG zůstanou (smazání RG je na Ondřejovi)
az resource list -g rg-lp-rag --query "[].id" -o tsv | ForEach-Object { az resource delete --ids $_ }
az keyvault purge --name <kvName>
az cognitiveservices account purge -n <openaiName> -g rg-lp-rag -l swedencentral
az ad app delete --id <CLIENT_ID>
```

Pozor: mazání po jednotlivých zdrojích může narážet na závislosti. Spolehlivější je, když Ondřej smaže celé RG.
