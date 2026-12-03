# Práce s repozitářem a pipeline v Azure DevOps

Návod pro tým: jak repozitář naklonovat, jak navrhovat změny přes pull requesty, jak nastavit pipeline,
která změny otestuje a nasadí, a co dělat, když nasazení selže.

Projekt: `CleverDecision / Seyfor_Interní_projekty`, repozitář `lp-rag-chatbot`.

```
změna v kódu ─► větev ─► pull request ─► Test (automaticky) ─► schválení PR ─► merge do main
                                                                                  │
                                         Deploy (po schválení v environmentu) ◄───┘
                                         docker build na agentovi → dočasně povolit IP agenta v ACR → push
                                         → pravidlo odebrat → nová revize Container App
```

---

## 1. Naklonování a první spuštění

1. V DevOps otevřete **Repos → Files → Clone** a zkopírujte HTTPS adresu.
2. Na počítači:

   ```powershell
   git clone https://dev.azure.com/CleverDecision/Seyfor_Intern%C3%AD_projekty/_git/lp-rag-chatbot
   cd lp-rag-chatbot
   ```

   Při prvním přístupu se otevře okno **Git Credential Manager**. Přihlaste se firemním účtem, žádné heslo ani token
   se nikam nezadává ručně.
3. Testy (nevolají žádnou službu v Azure):

   ```powershell
   cd rag-app
   pip install -r requirements.txt -r requirements-dev.txt
   python tests/run_all.py
   ```

4. Aplikace s maketou Azure pro práci na frontendu: `python tests/serve_mock.py` → http://127.0.0.1:8766

> Pracujte v naklonovaném repozitáři, ne v kopiích mimo git. Co není v repozitáři, pipeline nenasadí.

---

## 2. Jak navrhnout změnu (pull request)

1. Nová větev z aktuálního `main`:

   ```powershell
   git switch main
   git pull
   git switch -c feature/kratky-popis
   ```

2. Úpravy → testy (`python tests/run_all.py`) → commit a push:

   ```powershell
   git add -A
   git commit -m "Co se změnilo a proč"
   git push -u origin feature/kratky-popis
   ```

3. V DevOps **Repos → Pull requests → New pull request** (`feature/…` → `main`). Do popisu napište, co se mění
   a jak jste to ověřili.
4. Pipeline automaticky spustí **Test**. Výsledek je vidět přímo v pull requestu.
5. Po schválení kolegou dejte **Complete** (doporučeně *Squash commit* a smazat větev). Merge do `main` spustí
   nasazení (kapitola 5).

### Pravidla větve main (jednou nastaví správce projektu)

**Repos → Branches → `main` → … → Branch policies**:

| Pravidlo | Nastavení |
|---|---|
| Require a minimum number of reviewers | 1 (u malého týmu povolit „Allow requestors to approve their own changes“ jen výjimečně) |
| Check for linked work items | volitelně |
| Check for comment resolution | Required |
| **Build validation** | přidat pipeline `lp-rag-chatbot`, Trigger: Automatic, Policy requirement: **Required** |

Tím se do `main` nedostane nic, co neprošlo testy, a nikdo nemůže pushnout do `main` napřímo.

---

## 3. Co je potřeba v Azure (jednou, správce subscription)

Pipeline se do Azure přihlašuje přes **service connection**. Doporučený typ je *Workload identity federation*:
DevOps dostane krátkodobý token od Entra ID, **neukládá se žádné heslo ani secret**.

### 3a. Service connection

**Project settings → Service connections → New service connection → Azure Resource Manager**

| Pole | Hodnota |
|---|---|
| Identity type | App registration (automatic) |
| Credential | **Workload identity federation** |
| Scope level | Subscription → vybrat subscription |
| Resource group | `rg-lp-rag` |
| Service connection name | **`lp-rag-azure`** (pipeline s tímto názvem počítá) |
| Security | nezaškrtávat „Grant access permission to all pipelines“ – povolí se jen této pipeline při prvním běhu |

Vytvoření s rozsahem na resource group automaticky přidělí roli **Contributor** na `rg-lp-rag`. Kdo nemá právo
přidělovat role (Owner / User Access Administrator), požádá správce subscription.

> **Minimální oprávnění** (místo Contributor na celou RG):
>
> | Role | Kde | Proč |
> |---|---|---|
> | Reader | `rg-lp-rag` | najít ACR a Container App |
> | Contributor | ACR `acrlpragwds7re` | dočasně přidat/odebrat IP agenta v pravidlech sítě |
> | AcrPush | ACR `acrlpragwds7re` | nahrát image |
> | Container Apps Contributor | `ca-lp-rag-web` | přepnout aplikaci na novou image |
>
> Pipeline nepotřebuje přístup k datům (OpenAI, Search, Storage, Cosmos DB).

### 3b. Variable group

**Pipelines → Library → + Variable group**, název **`lp-rag`**:

| Proměnná | Hodnota |
|---|---|
| `subscriptionId` | ID subscription (není tajné, ale do repozitáře ho nedáváme) |
| `resourceGroup` | `rg-lp-rag` |

V *Pipeline permissions* povolte jen pipeline `lp-rag-chatbot`.

### 3c. Environment se schválením

**Pipelines → Environments → New environment** → název **`lp-rag-prod`**, Resource: *None*.
Pak **… → Approvals and checks → Approvals** → přidat schvalovatele (např. vás a vedoucího týmu).

Každé nasazení pak čeká, dokud ho někdo neschválí, a v environmentu je vidět historie: kdo, kdy a jakou verzi nasadil.

### 3d. Síť Container Registry

Pipeline nahrává image do ACR přes internet, proto ACR nesmí mít veřejný přístup úplně vypnutý.
**Portál → Container registry `acrlpragwds7re` → Settings → Networking → Public access**:

1. **Public network access: Selected networks** (ne *All networks*, ne *Disabled*),
2. **Firewall → Address range**: přidat povolené IP adresy (kancelář, VPN),
3. **Allow trusted Microsoft services to access this container registry**: ponechat zapnuté,
4. **Save**. Záložka *Private access* (privátní endpoint) zůstává beze změny – Container App si image dál stahuje
   přes privátní síť.

IP agenta DevOps se při každém běhu mění, proto ji do pravidel nedávejte – pipeline si ji přidá sama jen na dobu
pushe (kapitola 5) a pak ji odebere.

> Šablona `infra/main.bicep` nastavuje ACR do režimu *Selected networks* vždy (výchozí akce Deny). Trvale povolené IP
> jsou ty z parametru `serviceAllowedIpRanges` (`deploy.ps1 -ServiceAllowedIpRanges … / -AllowMyIp`). Pozor: každé
> nasazení infrastruktury nastaví seznam přesně podle parametrů – IP přidané ručně v portálu se tím odeberou.

---

## 4. Založení pipeline

1. **Pipelines → New pipeline → Azure Repos Git → `lp-rag-chatbot`**
2. **Existing Azure Pipelines YAML file** → větev `main`, cesta `/azure-pipelines.yml` → **Continue**
3. **Run** (nebo *Save*). Při prvním běhu DevOps požádá o povolení přístupu k variable group, service connection
   a environmentu → **Permit** (jednorázově).
4. Pipeline přejmenujte na `lp-rag-chatbot` (… → Rename), ať ji najde build validation z kapitoly 2.

Co pipeline dělá ([azure-pipelines.yml](../azure-pipelines.yml)):

| Fáze | Kdy běží | Co dělá | Doba |
|---|---|---|---|
| **Test** | každý push a pull request do `main` | offline testy s maketou Azure, kontrola Bicep šablon | ~2 min |
| **Deploy** | jen po merge do `main`, po schválení | `docker build` na agentovi → dočasně povolit IP agenta v ACR → push → pravidlo odebrat → Container App na novou image → kontrola, že nová revize je *Healthy* | 4–6 min |

Image má tag podle čísla buildu (např. `rag-app:20261201.3`), takže v ACR i v Container App je jasně vidět,
který build běží.

Změna jen v dokumentaci (`docs/`, `*.md`) pipeline nespouští.

---

## 5. Nasazení krok za krokem

1. Pull request se zmerguje do `main` → pipeline se spustí sama.
2. Proběhne **Test**. Když selže, nasazení se nespustí.
3. Fáze **Deploy** čeká na schválení: schvalovatel dostane e-mail, nebo otevře běh pipeline → **Review → Approve**.
4. Pipeline nasadí a ověří, že nová revize běží. Výsledek: zelený běh + záznam v **Environments → lp-rag-prod**.
5. Po nasazení obnovte aplikaci v prohlížeči s **Ctrl+F5**.

Ruční nasazení (např. po změně jen v nastavení): **Pipelines → lp-rag-chatbot → Run pipeline** → větev `main`.

### Jak se pipeline dostane do ACR

ACR pouští přes internet jen povolené IP adresy a agent DevOps má při každém běhu jinou. Pipeline proto:

1. sestaví image (`docker build`) – ještě bez přístupu do ACR,
2. zjistí svou veřejnou IP (`api.ipify.org`) a **dočasně ji přidá** do pravidel ACR
   (`az acr network-rule add` pod identitou service connection),
3. přihlásí se do ACR stejnou identitou (`az acr login`, žádné heslo) a nahraje image; pravidlo se projeví
   do ~1 minuty, push se proto zkouší opakovaně,
4. **pravidlo vždy odebere** – i když push selže (`trap … EXIT`),
5. přepne Container App na novou image; ta si ji stáhne přes privátní endpoint svou managed identitou.

IP agenta je tak v ACR povolená jen desítky sekund během pushe. Záloha pro ruční nasazení je `deploy-app.ps1`
z notebooku (Docker Desktop): dělá totéž – build lokálně, dočasně přidá IP notebooku do ACR, push vaším Entra
účtem (AcrPush přes skupinu vývojářů), pravidlo odebere a přepne Container App:
`./deploy-app.ps1 -SubscriptionId <SUB_ID> -ResourceGroup rg-lp-rag`.

---

## 6. Když se něco pokazí

| Příznak | Příčina / řešení |
|---|---|
| Test selhal | Otevřete běh → krok *Offline testy* → řádky `FAIL`. Opravte ve větvi a pushněte znovu, PR se přetestuje sám. |
| `Could not find … service connection lp-rag-azure` / `variable group lp-rag` | Chybí nebo je jinak pojmenovaná (kapitola 3), nebo nebyla povolena pro pipeline → otevřít běh → **Permit**. |
| `AuthorizationFailed` | Service connection nemá roli na `rg-lp-rag` (kapitola 3a). |
| `ACR … má vypnutý veřejný přístup` | ACR je v režimu *Disabled* – nastavte *Selected networks* (kapitola 3d). |
| `docker build` selhal | Chyba v `requirements.txt` nebo `Dockerfile`. Ověřit lokálně: `docker build rag-app`. |
| `Push do ACR se nepovedl` | Pravidlo se neprojevilo do 3 minut, nebo service connection nemá roli *AcrPush* / *Contributor* na ACR (kapitola 3a). Spusťte znovu (*Rerun failed jobs*). |
| Varování `Pravidlo pro … se nepodařilo odebrat` | Nasazení proběhlo, ale v ACR → Networking zůstala IP agenta. Odeberte ji ručně (je to adresa, kterou nemáte v seznamu povolených). |
| `Nová revize nedostala provoz nebo není Healthy` | Aplikace po startu padá. **Portál → ca-lp-rag-web → Monitoring → Log stream** nebo Revisions → nová revize → *Console logs*. Vrátit předchozí verzi viz níže. |

### Vrácení předchozí verze (rollback)

Nejrychleji v portálu: **ca-lp-rag-web → Revisions and replicas** → předchozí revize → **Activate**
a v *Traffic* jí dát 100 %. Nebo z příkazové řádky:

```powershell
az containerapp revision list -n ca-lp-rag-web -g rg-lp-rag -o table
az containerapp ingress traffic set -n ca-lp-rag-web -g rg-lp-rag --revision-weight <predchozi-revize>=100
```

Trvalá oprava pak jde normálně přes pull request (nebo `git revert` vadného commitu → PR → merge).

---

## 7. Co pipeline nedělá

- **Infrastrukturu** (VNET, OpenAI, Search, Cosmos DB…) nenasazuje. Ta se mění zřídka a ručně skripty
  `deploy.ps1` (Cosmos DB je její součástí, `deploy-cosmos.ps1` jen pro doplnění do starého prostředí) vždy nejdřív s `-WhatIf`. Šablony ale pipeline v každém běhu zkontroluje.
- **Nepřeindexovává dokumenty.** Po změně chunkingu je potřeba v aplikaci kliknout na *Přeindexovat všechny
  dokumenty* (Nastavení → Chunking), nebo z notebooku s IP v allowlistu
  `./rag.ps1 -ResourceGroup rg-lp-rag ingest --from-blob --reset …`.
- **Nepouští evaluaci nad skutečnými modely** (stojí tokeny a potřebuje přístup ke službám). Dělá se ručně z notebooku,
  jehož IP je v allowlistu (`./rag.ps1 -ResourceGroup rg-lp-rag eval …`, `… sweep …`), viz [rag-app/README.md](../rag-app/README.md).

---

## 8. Pokud přejdeme na Azure App Service

S App Service (Web App) by fáze Deploy byla jednodušší – bez Dockeru a ACR:

1. dočasně povolit veřejnou IP agenta jen na nasazovacím endpointu (`--scm-site true`),
2. nasadit zip krokem `AzureWebApp@1` (přihlášení přes Entra ID, basic auth vypnutý),
3. pravidlo vždy odebrat (`condition: always()`).

Web zůstává jen pro povolené IP adresy, nasazovací endpoint je mimo nasazení zavřený. Service connection by
potřebovala jen roli *Website Contributor* na té jedné Web App.
