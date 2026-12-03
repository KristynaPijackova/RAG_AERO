"""
Benchmarkový korpus: 4 ukázkové dokumenty typu, jaký bude mít LP (směrnice, provozní řád, technický návod).

Obsah je smyšlený, ale stavbou odpovídá skutečným dokumentům: články a paragrafy, odstavce (1), (2),
výjimky na konci článku, číslované postupy, tabulky limitů a chyb, desetinné číslování 1.1.1, přílohy.
Dokumenty jsou dost dlouhé, aby pevná délka 2 000 znaků musela řezat přes články, postupy a tabulky.

    python -m eval.benchmark.make_corpus             # → eval/benchmark/docs/*.docx a *.pdf (PDF přes MS Word)
    python -m eval.benchmark.make_corpus --out C:/data/benchmark --no-pdf    # jen DOCX

PDF je nejtěžší případ: pypdf z něj vytáhne čistý text bez stylů nadpisů. DOCX má nadpisy jako styly.
Otázky s klíčovými fakty jsou v eval/benchmark/questions.csv.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import docx
from docx.shared import Pt

OUT = Path(__file__).parent / "docs"

# Prvky: ("title"|"h1"|"h2"|"p", text) · ("steps", úvod, [kroky]) · ("bullets", [položky]) · ("table", záhlaví, [řádky])
DOCS: dict[str, list[tuple]] = {
    "smernice__bezpecnost-provozni-plochy": [
        ("title", "SMĚRNICE O BEZPEČNOSTI NA PROVOZNÍ PLOŠE"),
        ("p", "Číslo směrnice: S-27/2025. Vydává: ředitel úseku provozu. Garant: oddělení bezpečnosti provozu."),
        ("h1", "Článek 1 Účel a rozsah"),
        ("p", "(1) Tato směrnice stanoví pravidla pro pohyb osob a vozidel na provozní ploše letiště, zejména na odbavovacích stáních, obslužných komunikacích a v blízkosti letadel."),
        ("p", "(2) Směrnice je závazná pro všechny zaměstnance letiště, zaměstnance handlingových společností, dodavatele a další osoby, kterým byl povolen vstup na provozní plochu."),
        ("p", "(3) Směrnice se nevztahuje na pohyb letadel, který upravují předpisy řízení letového provozu."),
        ("h1", "Článek 2 Pojmy"),
        ("p", "(1) Provozní plochou se rozumí část letiště určená pro pohyb letadel a obslužných vozidel, včetně odbavovacích stání a obslužných komunikací."),
        ("p", "(2) Odbavovacím stáním se rozumí vymezená plocha, na které letadlo stojí během odbavení cestujících, zavazadel a nákladu."),
        ("p", "(3) Vedoucím směny provozu se rozumí zaměstnanec odpovědný za provoz provozní plochy v dané směně. Dispečinkem se rozumí provozní dispečink letiště dosažitelný nepřetržitě na lince 2000."),
        ("h1", "Článek 3 Vstup na provozní plochu"),
        ("p", "(1) Na provozní plochu smí vstoupit jen osoba s platnou identifikační kartou s oprávněním pro provozní plochu."),
        ("p", "(2) Každá osoba na provozní ploše musí nosit reflexní vestu třídy 2 nebo pracovní oděv s reflexními prvky stejné třídy."),
        ("p", "(3) Osoba bez oprávnění smí vstoupit na provozní plochu jen v doprovodu osoby s oprávněním, která za ni po celou dobu odpovídá."),
        ("p", "(4) Vstup na pojezdové dráhy a vzletové a přistávací dráhy je zakázán bez povolení řídící věže."),
        ("h1", "Článek 4 Rychlostní limity"),
        ("p", "(1) Řidiči vozidel na provozní ploše jsou povinni dodržovat tyto nejvyšší povolené rychlosti:"),
        ("table", ["Oblast", "Nejvyšší rychlost", "Poznámka"], [
            ["Obslužné komunikace", "30 km/h", "pokud dopravní značení nestanoví jinak"],
            ["Odbavovací stání", "10 km/h", "platí i pro prázdná stání"],
            ["Do 15 metrů od letadla", "5 km/h", "pouze se zapnutým výstražným majákem"],
            ["Prostor pod mostem pro cestující", "5 km/h", "výška vozidla nejvýše 3,8 m"],
        ]),
        ("p", "(2) Za snížené viditelnosti pod 400 metrů se nejvyšší rychlost na obslužných komunikacích snižuje na 15 km/h."),
        ("p", "(3) Rychlostní limity podle odstavce 1 nemusí dodržovat vozidla hasičské záchranné služby letiště při zásahu a vozidla doprovázející letadlo na pokyn řídící věže."),
        ("h1", "Článek 5 Výjimky"),
        ("p", "(1) Výjimku z ustanovení této směrnice může povolit pouze vedoucí směny provozu, a to písemně."),
        ("p", "(2) Žádost o výjimku se podává nejméně 3 pracovní dny před jejím požadovaným začátkem prostřednictvím formuláře VYJ-01."),
        ("p", "(3) Výjimku lze povolit nejdéle na 30 dní. Opakovaná výjimka pro stejnou činnost vyžaduje souhlas vedoucího oddělení bezpečnosti provozu."),
        ("p", "(4) V naléhavých případech, kdy hrozí škoda nebo ohrožení provozu, může výjimku povolit ústně dispečer. Žadatel je povinen výjimku dodatečně doložit písemně do 24 hodin."),
        ("h1", "Článek 6 Postup při úniku pohonných hmot"),
        ("p", "(1) Únikem pohonných hmot se rozumí jakýkoli únik leteckého paliva, nafty, benzinu nebo hydraulické kapaliny o ploše větší než 1 m2."),
        ("steps", "(2) Osoba, která únik zjistí, postupuje takto:", [
            "Zastaví motor vozidla a vypne všechny zdroje zapálení v okolí.",
            "Okamžitě ohlásí únik na dispečink na lince 2000 a uvede místo, druh a odhadovaný rozsah úniku.",
            "Ohradí místo úniku výstražnými kužely ve vzdálenosti nejméně 10 metrů.",
            "Zamezí vstupu osob a vjezdu vozidel do ohraženého prostoru.",
            "Pokud je to bezpečné, zabrání dalšímu šíření úniku sorpčním materiálem z nejbližší havarijní soupravy.",
            "Neodstraňuje kontaminovaný materiál sám, vyčká příjezdu hasičské záchranné služby.",
            "Po předání místa hasičům vyplní hlášení o události podle článku 8.",
        ]),
        ("p", "(3) Při úniku pod letadlem s cestujícími na palubě dispečink neprodleně informuje velitele letadla a handlingového agenta."),
        ("h1", "Článek 7 Zimní provoz"),
        ("p", "(1) Zimním provozem se rozumí období vyhlášené vedoucím směny provozu při sněžení, náledí nebo teplotě vozovky pod 0 °C."),
        ("p", "(2) Během zimního provozu se nejvyšší rychlost na obslužných komunikacích snižuje na 20 km/h a na odbavovacích stáních na 5 km/h."),
        ("p", "(3) Během zimního provozu mají přednost vozidla zimní údržby. Ostatní vozidla jim musí uvolnit cestu a zastavit nejméně 20 metrů od pracujícího pluhu."),
        ("p", "(4) Je zakázáno parkovat vozidla na hranách odbavovacích stání, aby nebránila odklízení sněhu."),
        ("h1", "Článek 8 Hlášení událostí"),
        ("p", "(1) Každou událost, která ohrozila nebo mohla ohrozit bezpečnost provozu, je zaměstnanec povinen nahlásit nejpozději do 2 hodin od jejího zjištění."),
        ("p", "(2) Hlášení se podává na formuláři BEZ-03 v systému hlášení událostí. Při nedostupnosti systému se hlášení podá telefonicky na dispečink a formulář se vyplní dodatečně."),
        ("p", "(3) Hlášení události nesmí být důvodem k postihu oznamovatele, pokud událost nezpůsobil úmyslně nebo hrubou nedbalostí."),
        ("h1", "Článek 9 Závěrečná ustanovení"),
        ("p", "(1) Tato směrnice nabývá účinnosti dnem 1. 3. 2025."),
        ("p", "(2) Dnem účinnosti této směrnice se ruší směrnice S-12/2021 o pohybu na provozní ploše."),
    ],
    "navod__odbavovaci-pas-op200": [
        ("title", "TECHNICKÝ NÁVOD K OBSLUZE ODBAVOVACÍHO PÁSU OP-200"),
        ("p", "Verze návodu 3.1. Určeno pro obsluhu odbavovacích přepážek v terminálu 1 a 2."),
        ("h1", "1 Úvod"),
        ("p", "Odbavovací pás OP-200 slouží k vážení, označení a předání odbavených zavazadel do systému třídění zavazadel. Pás se skládá z vážicí části, štítkovací části a předávacího pásu."),
        ("p", "Obsluhu smí provádět pouze proškolený zaměstnanec s platným osvědčením o zaškolení na zařízení OP-200."),
        ("h1", "2 Bezpečnostní pokyny"),
        ("bullets", [
            "Nikdy nesahejte do prostoru mezi pásy za chodu zařízení.",
            "Před čištěním nebo odstraňováním zaseknutého zavazadla vždy stiskněte tlačítko nouzového zastavení.",
            "Nepokládejte na pás předměty, které nejsou zavazadly cestujících.",
            "Při kouři nebo zápachu spáleniny pás okamžitě zastavte a volejte servis.",
        ]),
        ("h1", "3 Spuštění pásu"),
        ("steps", "Před začátkem odbavení spusťte pás v tomto pořadí:", [
            "Zkontrolujte, že na pásu ani v jeho okolí nejsou žádné předměty.",
            "Otočte hlavním vypínačem na boku přepážky do polohy ZAP.",
            "Vyčkejte, až kontrolka READY na ovládacím panelu svítí zeleně, obvykle do 30 sekund.",
            "Přihlaste se do odbavovací aplikace svým osobním číslem.",
            "Proveďte nulování váhy tlačítkem TARA při prázdném pásu.",
            "Vložte do tiskárny role štítků a vytiskněte zkušební štítek.",
            "Ověřte, že se předávací pás rozjede po stisku tlačítka PŘEDAT.",
            "Pokud kterýkoli krok selže, pás nepoužívejte a postupujte podle kapitoly 5.",
        ]),
        ("h1", "4 Odbavení zavazadla"),
        ("h2", "4.1 Standardní zavazadlo"),
        ("p", "Zavazadlo položte na vážicí část tak, aby celé leželo na pásu. Hmotnost se zobrazí na panelu a automaticky se přenese do aplikace. Štítek připevněte na rukojeť zavazadla."),
        ("p", "Nejvyšší hmotnost jednoho odbaveného zavazadla je 32 kg. Zavazadlo těžší než 32 kg nelze odbavit a cestujícímu je nutné doporučit přebalení."),
        ("h2", "4.2 Nadrozměrné zavazadlo"),
        ("p", "Za nadrozměrné se považuje zavazadlo, jehož součet tří rozměrů přesahuje 158 cm, nebo zavazadlo nepravidelného tvaru, například lyže, kočárek či sportovní vybavení."),
        ("steps", "Nadrozměrné zavazadlo odbavte takto:", [
            "Zvažte zavazadlo na vážicí části nebo na samostatné váze u přepážky 12.",
            "V aplikaci označte zavazadlo příznakem NADROZMĚR.",
            "Připevněte štítek a oranžový pruh NADROZMĚR.",
            "Zavazadlo nepředávejte na pás, cestujícího odešlete k přepážce pro nadrozměrná zavazadla v hale B.",
        ]),
        ("h1", "5 Poruchy a jejich řešení"),
        ("p", "Při poruše se na ovládacím panelu zobrazí kód chyby. Postupujte podle následující tabulky. Pokud chyba trvá déle než 10 minut, volejte servis."),
        ("table", ["Kód", "Příčina", "Řešení"], [
            ["E01", "Zaseknuté zavazadlo na předávacím pásu", "Stiskněte nouzové zastavení, uvolněte zavazadlo a pás znovu spusťte tlačítkem RESET."],
            ["E02", "Přetížení vážicí části nad 50 kg", "Odeberte zavazadlo, vyčkejte 5 sekund a proveďte nulování tlačítkem TARA."],
            ["E03", "Aktivované nouzové zastavení", "Odjistěte tlačítko nouzového zastavení otočením doprava a stiskněte RESET."],
            ["E04", "Výpadek čtečky štítků", "Vytiskněte štítek znovu. Pokud chyba trvá, přepněte přepážku do režimu ručního odbavení a volejte servis."],
            ["E05", "Porucha tiskárny štítků", "Zkontrolujte roli štítků a vyčistěte tiskovou hlavu čisticí kartou."],
        ]),
        ("h1", "6 Údržba"),
        ("h2", "6.1 Denní údržba"),
        ("p", "Na konci každé směny otřete vážicí část vlhkým hadříkem a zkontrolujte, že na pásu nezůstaly štítky ani cizí předměty."),
        ("h2", "6.2 Týdenní údržba"),
        ("p", "Jednou týdně, vždy v pondělí ranní směnu, vyčistěte optická čidla předávacího pásu suchou utěrkou a proveďte kontrolní vážení se závažím 10 kg. Odchylka nesmí přesáhnout 0,1 kg."),
        ("h1", "7 Kontakty"),
        ("p", "Servis odbavovacích pásů je dostupný nepřetržitě na interní lince 4410. Mimo pracovní dobu servisu volejte dispečink na lince 2000."),
    ],
    "smernice__pristupova-prava": [
        ("title", "SMĚRNICE O PŘIDĚLOVÁNÍ PŘÍSTUPOVÝCH PRÁV"),
        ("p", "Číslo směrnice: S-31/2025. Garant: bezpečnostní manažer letiště."),
        ("h1", "§ 1 Předmět úpravy"),
        ("p", "Tato směrnice upravuje vydávání identifikačních karet, přidělování přístupových práv do jednotlivých oblastí letiště a postup při ztrátě nebo odcizení karty."),
        ("h1", "§ 2 Kategorie identifikačních karet"),
        ("p", "Identifikační karty se vydávají v těchto barvách podle oblasti, do které opravňují ke vstupu:"),
        ("table", ["Barva karty", "Oblast", "Pro koho"], [
            ["Červená", "vyhrazený bezpečnostní prostor (SRA)", "zaměstnanci s prací na provozní ploše a v třídírně zavazadel"],
            ["Modrá", "kancelářské a technické prostory", "administrativní a techničtí zaměstnanci"],
            ["Zelená", "neveřejná část terminálu", "zaměstnanci obchodů a služeb v terminálu"],
            ["Žlutá", "všechny oblasti pouze s doprovodem", "návštěvy a krátkodobí dodavatelé"],
        ]),
        ("h1", "§ 3 Žádost o kartu"),
        ("p", "(1) Žádost o vydání karty se podává na formuláři PP-01 nejméně 10 pracovních dnů před požadovaným datem vydání."),
        ("p", "(2) Žádost schvaluje vedoucí útvaru žadatele a následně bezpečnostní manažer letiště. Bez obou schválení nelze kartu vydat."),
        ("p", "(3) K žádosti se přikládá výpis z rejstříku trestů ne starší 3 měsíců a potvrzení o absolvování bezpečnostního školení."),
        ("h1", "§ 4 Bezpečnostní školení"),
        ("p", "(1) Před vydáním karty musí žadatel absolvovat bezpečnostní školení v rozsahu 4 hodin zakončené testem. Školení se opakuje každé 2 roky."),
        ("p", "(2) Výjimkou je dočasná karta podle § 6, kterou lze vydat bez školení."),
        ("h1", "§ 5 Platnost karty"),
        ("p", "(1) Karta se vydává na dobu trvání pracovního poměru nebo smlouvy, nejdéle však na 5 let."),
        ("p", "(2) Platnost karty končí dnem skončení pracovního poměru. Kartu je nutné vrátit nejpozději poslední pracovní den na oddělení ochrany letiště."),
        ("h1", "§ 6 Dočasná karta"),
        ("p", "(1) Pro krátkodobé činnosti lze vydat dočasnou kartu s platností nejvýše 30 dní."),
        ("p", "(2) Držitel dočasné karty se smí pohybovat pouze v doprovodu zaměstnance s platnou kartou stejné nebo vyšší kategorie."),
        ("h1", "§ 7 Ztráta a odcizení karty"),
        ("p", "(1) Ztrátu nebo odcizení karty je držitel povinen nahlásit nejpozději do 1 hodiny od zjištění na bezpečnostní dispečink na lince 2222."),
        ("p", "(2) Karta se okamžitě zablokuje. Za vydání náhradní karty se účtuje poplatek 500 Kč, který se nevybírá při odcizení doloženém protokolem Policie ČR."),
        ("h1", "§ 8 Účinnost"),
        ("p", "Tato směrnice nabývá účinnosti dnem 1. 6. 2025."),
    ],
    "provozni-rad__parkoviste-zamestnancu": [
        ("title", "PROVOZNÍ ŘÁD PARKOVIŠTĚ ZAMĚSTNANCŮ"),
        ("h1", "KAPITOLA 1 Obecná ustanovení"),
        ("h2", "1.1 Rozsah platnosti"),
        ("p", "Provozní řád platí pro parkoviště zaměstnanců P1 až P5 v areálu letiště a pro všechny řidiče, kteří na ně vjíždějí."),
        ("h2", "1.2 Provozovatel"),
        ("p", "Provozovatelem parkovišť je oddělení správy areálu. Dohled nad dodržováním provozního řádu vykonává ostraha areálu."),
        ("h1", "KAPITOLA 2 Parkování"),
        ("h2", "2.1 Oprávnění k vjezdu"),
        ("p", "Vjezd je povolen pouze vozidlům s platnou parkovací kartou zaměstnance, která se načte u vjezdové závory. Parkovací karta se vyzvedává na recepci správy areálu v budově C."),
        ("h2", "2.2 Parkovací zóny"),
        ("table", ["Zóna", "Určení", "Kapacita"], [
            ["P1", "vedoucí zaměstnanci a služební vozidla", "60 míst"],
            ["P2", "zaměstnanci s denní pracovní dobou", "250 míst"],
            ["P3", "směnoví zaměstnanci", "400 míst"],
            ["P4", "elektromobily s nabíjením", "40 míst"],
            ["P5", "dodavatelé a servisní firmy", "80 míst"],
        ]),
        ("h2", "2.3 Zakázané činnosti"),
        ("bullets", [
            "Parkovat mimo vyznačená parkovací místa a na místech pro osoby se zdravotním postižením bez oprávnění.",
            "Nechávat vozidlo na parkovišti déle než 14 dní bez oznámení správě areálu.",
            "Mýt vozidla a provádět opravy vozidel.",
            "Nabíjet elektromobily mimo zónu P4.",
        ]),
        ("h1", "KAPITOLA 3 Odtah vozidel"),
        ("p", "Vozidlo, které brání provozu nebo stojí na parkovišti v rozporu s tímto řádem, může být odtaženo na náklady provozovatele vozidla."),
        ("steps", "Odtah probíhá takto:", [
            "Ostraha areálu pořídí fotodokumentaci a záznam o porušení provozního řádu.",
            "Ostraha se pokusí kontaktovat držitele parkovací karty telefonicky.",
            "Pokud držitel do 30 minut vozidlo nepřeparkuje, ostraha objedná odtahovou službu.",
            "Vozidlo se odtáhne na odstavnou plochu u brány 4.",
            "Vozidlo lze vyzvednout po úhradě nákladů odtahu na recepci správy areálu.",
        ]),
        ("h1", "KAPITOLA 4 Ceník"),
        ("p", "Parkování zaměstnanců s platnou parkovací kartou v zónách P1 až P4 je bezplatné."),
        ("table", ["Položka", "Cena"], [
            ["Parkování dodavatele v zóně P5, za každý započatý den", "150 Kč"],
            ["Náhradní parkovací karta", "200 Kč"],
            ["Odtah vozidla", "2 500 Kč"],
            ["Uložení odtaženého vozidla, za každý den", "300 Kč"],
        ]),
        ("h1", "PŘÍLOHA A Kontakty"),
        ("p", "Správa areálu, recepce budovy C: linka 3100, pracovní dny 7:00 až 15:30. Ostraha areálu: linka 3333, nepřetržitě."),
    ],
}


# --- Rozšíření: delší dokumenty (víc obecných článků) --------------------------------------------
def _insert_before(name: str, marker: str, elements: list[tuple]) -> None:
    els = DOCS[name]
    idx = next(i for i, e in enumerate(els) if e[0] in ("h1", "h2") and e[1].startswith(marker))
    els[idx:idx] = elements


_insert_before("smernice__bezpecnost-provozni-plochy", "Článek 9", [
    ("h1", "Článek 10 Odpovědnost a kontrola"),
    ("p", "(1) Za dodržování této směrnice odpovídají vedoucí zaměstnanci jednotlivých útvarů a smluvních partnerů ve svém rozsahu působnosti."),
    ("p", "(2) Kontrolu dodržování směrnice provádí oddělení bezpečnosti provozu namátkově, nejméně jednou za měsíc na každém odbavovacím stání."),
    ("p", "(3) O kontrole se pořizuje záznam v systému kontrol. Zjištěné nedostatky se předávají vedoucímu dotčeného útvaru k nápravě ve lhůtě 14 dní."),
    ("h1", "Článek 11 Sankce"),
    ("p", "(1) Za porušení této směrnice může oddělení bezpečnosti provozu odebrat řidiči oprávnění k řízení na provozní ploše na dobu 1 až 6 měsíců."),
    ("p", "(2) Opakované překročení rychlostního limitu o více než 10 km/h je důvodem k trvalému odebrání oprávnění k řízení na provozní ploše."),
    ("p", "(3) Smluvním partnerům lze za porušení směrnice uložit smluvní pokutu podle podmínek smlouvy."),
    ("h1", "Článek 12 Školení řidičů"),
    ("p", "(1) Oprávnění k řízení na provozní ploše se uděluje po absolvování školení řidičů v rozsahu 8 hodin a praktické zkoušce."),
    ("p", "(2) Oprávnění platí 2 roky. Pro jeho prodloužení je nutné absolvovat opakovací školení v rozsahu 2 hodin."),
    ("p", "(3) Školení zajišťuje středisko výcviku letiště. Termíny školení se zveřejňují na intranetu v sekci Výcvik."),
])
_insert_before("smernice__pristupova-prava", "§ 8", [
    ("h1", "§ 7a Povinnosti držitele karty"),
    ("p", "(1) Držitel karty je povinen nosit kartu viditelně na vrchním oděvu po celou dobu pobytu v neveřejné části letiště."),
    ("p", "(2) Držitel nesmí kartu půjčit jiné osobě ani umožnit vstup jiné osobě na svou kartu. Porušení je důvodem k okamžitému odebrání karty."),
    ("p", "(3) Držitel je povinen oznámit změnu pracovního zařazení do 5 pracovních dnů, aby mohla být upravena přístupová práva."),
    ("h1", "§ 7b Kontrola přístupových práv"),
    ("p", "(1) Oddělení ochrany letiště jednou ročně ověřuje u vedoucích útvarů, zda přidělená přístupová práva odpovídají pracovní náplni."),
    ("p", "(2) Přístupová práva, která nebyla 90 dní použita, se automaticky pozastaví. Obnovu lze požádat na formuláři PP-02."),
])

# --- Matoucí dokumenty: podobná témata a slova, jiné hodnoty ---------------------------------------
DOCS.update({
    "smernice__bezpecnost-hangar": [
        ("title", "SMĚRNICE O BEZPEČNOSTI V HANGÁRECH ÚDRŽBY"),
        ("p", "Číslo směrnice: S-28/2025. Garant: vedoucí údržby letadel."),
        ("h1", "Článek 1 Rozsah"),
        ("p", "(1) Směrnice platí pro hangáry údržby H1 a H2 a pro odstavné plochy před hangáry."),
        ("h1", "Článek 2 Pohyb vozidel v hangáru"),
        ("p", "(1) Nejvyšší rychlost vozidel v hangáru je 5 km/h, na odstavné ploše před hangárem 15 km/h."),
        ("p", "(2) Vozidla se spalovacím motorem smí do hangáru vjíždět jen s odsáváním výfukových plynů."),
        ("h1", "Článek 3 Výjimky"),
        ("p", "(1) Výjimky z této směrnice povoluje vedoucí údržby letadel na dobu nejvýše 7 dní."),
        ("p", "(2) Žádost se podává elektronicky nejméně 1 pracovní den předem."),
        ("h1", "Článek 4 Únik provozních kapalin v hangáru"),
        ("steps", "(1) Při úniku provozních kapalin v hangáru postupujte takto:", [
            "Zastavte práci na letadle a vypněte pozemní zdroj.",
            "Ohlaste únik mistrovi směny údržby na lince 2500.",
            "Použijte sorpční rohože z ekologické skříně u vrat hangáru.",
            "Kontaminované rohože uložte do červeného kontejneru na nebezpečný odpad.",
        ]),
        ("h1", "Článek 5 Hlášení"),
        ("p", "(1) Události v hangáru se hlásí do 24 hodin na formuláři HAN-02."),
        ("h1", "Článek 6 Účinnost"),
        ("p", "Směrnice nabývá účinnosti dnem 1. 4. 2025 a ruší směrnici S-05/2020."),
    ],
    "navod__samoobsluzny-kiosk-ks10": [
        ("title", "NÁVOD K OBSLUZE SAMOOBSLUŽNÉHO ODBAVOVACÍHO KIOSKU KS-10"),
        ("h1", "1 Účel zařízení"),
        ("p", "Kiosk KS-10 umožňuje cestujícím samostatné odbavení a tisk palubní vstupenky a zavazadlového štítku. Obsluha kiosku pouze dohlíží a pomáhá cestujícím."),
        ("h1", "2 Spuštění kiosku"),
        ("steps", "Ráno spusťte kiosk takto:", [
            "Odemkněte servisní dvířka klíčem K-10.",
            "Zapněte jistič uvnitř kiosku.",
            "Počkejte na úvodní obrazovku, trvá to přibližně 2 minuty.",
            "Zkontrolujte papír v tiskárně palubních vstupenek.",
        ]),
        ("h1", "3 Zavazadla"),
        ("p", "Na samoobslužném výdeji zavazadel lze odbavit zavazadlo do hmotnosti 23 kg. Těžší zavazadla musí cestující odbavit u přepážky."),
        ("h1", "4 Chybová hlášení"),
        ("table", ["Kód", "Význam", "Postup"], [
            ["E01", "Chybí papír", "Doplňte roli papíru do tiskárny."],
            ["E02", "Neplatná rezervace", "Pošlete cestujícího k přepážce dopravce."],
            ["E03", "Ztráta spojení se serverem", "Restartujte kiosk jističem."],
            ["E04", "Zaseknutý doklad ve čtečce", "Otevřete čtečku a doklad opatrně vyjměte."],
        ]),
        ("h1", "5 Servis"),
        ("p", "Servis kiosků je dostupný na lince 4420 v pracovní dny od 6:00 do 22:00."),
    ],
    "smernice__navstevy-a-doprovod": [
        ("title", "SMĚRNICE PRO NÁVŠTĚVY A DOPROVOD"),
        ("h1", "Článek 1 Návštěvní karta"),
        ("p", "(1) Návštěvník obdrží žlutou návštěvní kartu na recepci budovy A po předložení dokladu totožnosti."),
        ("p", "(2) Návštěvní karta platí nejdéle 1 den a musí být vrácena při odchodu."),
        ("h1", "Článek 2 Doprovod"),
        ("p", "(1) Návštěvníka v neveřejné části letiště musí po celou dobu doprovázet zaměstnanec s červenou nebo modrou kartou."),
        ("p", "(2) Jeden doprovázející zaměstnanec smí doprovázet nejvýše 5 návštěvníků."),
        ("h1", "Článek 3 Ztráta návštěvní karty"),
        ("p", "(1) Ztrátu návštěvní karty je doprovázející zaměstnanec povinen nahlásit do 30 minut na bezpečnostní dispečink na lince 2222."),
        ("p", "(2) Za ztracenou návštěvní kartu se účtuje poplatek 200 Kč."),
    ],
    "provozni-rad__parkoviste-cestujicich": [
        ("title", "PROVOZNÍ ŘÁD PARKOVIŠŤ PRO CESTUJÍCÍ"),
        ("h1", "KAPITOLA 1 Parkoviště"),
        ("h2", "1.1 Přehled parkovišť"),
        ("p", "Pro cestující jsou určena parkoviště P-Express u terminálu 1, P-Standard a P-Long pro dlouhodobé parkování."),
        ("h1", "KAPITOLA 2 Ceník"),
        ("table", ["Parkoviště", "Cena"], [
            ["P-Express, každá započatá hodina", "200 Kč"],
            ["P-Standard, každý započatý den", "450 Kč"],
            ["P-Long, každý započatý den", "190 Kč"],
            ["Odtah vozidla", "3 500 Kč"],
        ]),
        ("h1", "KAPITOLA 3 Odtah"),
        ("p", "Vozidlo stojící mimo vyznačená místa nebo déle než 30 dní bez rezervace může být odtaženo. Vyzvednout ho lze na pokladně parkoviště P-Standard."),
    ],
})


def build_docx(name: str, elements: list[tuple]) -> Path:
    d = docx.Document()
    d.styles["Normal"].font.name = "Calibri"
    d.styles["Normal"].font.size = Pt(11)
    for el in elements:
        kind = el[0]
        if kind == "title":
            d.add_heading(el[1], level=0)
        elif kind == "h1":
            d.add_heading(el[1], level=1)
        elif kind == "h2":
            d.add_heading(el[1], level=2)
        elif kind == "p":
            d.add_paragraph(el[1])
        elif kind == "steps":
            d.add_paragraph(el[1])
            for i, step in enumerate(el[2], 1):
                d.add_paragraph(f"{i}. {step}")
        elif kind == "bullets":
            for item in el[1]:
                d.add_paragraph(f"– {item}")
        elif kind == "table":
            header, rows = el[1], el[2]
            t = d.add_table(rows=1 + len(rows), cols=len(header))
            t.style = "Table Grid"
            for ci, h in enumerate(header):
                t.cell(0, ci).text = h
            for ri, row in enumerate(rows, 1):
                for ci, val in enumerate(row):
                    t.cell(ri, ci).text = val
    path = OUT / f"{name}.docx"
    d.save(path)
    return path


def to_pdf(paths: list[Path]) -> None:
    """DOCX → PDF přes Microsoft Word (COM). Bez Wordu se PDF přeskočí."""
    files = ";".join(str(p.resolve()) for p in paths)
    script = (f"$w = New-Object -ComObject Word.Application; $w.Visible = $false; "
              f"foreach ($f in '{files}'.Split(';')) {{ $d = $w.Documents.Open($f); "
              f"$d.SaveAs2([IO.Path]::ChangeExtension($f, 'pdf'), 17); $d.Close() }}; $w.Quit()")
    try:
        subprocess.run(["pwsh", "-NoProfile", "-Command", script], check=True, timeout=300)
    except Exception as e:
        print(f"PDF se nepodařilo vytvořit (chybí MS Word?): {e}", file=sys.stderr)


def main() -> None:
    global OUT
    import argparse
    ap = argparse.ArgumentParser(description="Vytvoří benchmarkový korpus (DOCX, a PDF přes MS Word, je-li k dispozici).")
    ap.add_argument("--out", type=Path, default=OUT, help="cílová složka (např. C:/data/benchmark)")
    ap.add_argument("--no-pdf", action="store_true", help="jen DOCX (na Linuxu bez Wordu)")
    a = ap.parse_args()
    OUT = a.out
    OUT.mkdir(parents=True, exist_ok=True)
    paths = [build_docx(name, els) for name, els in DOCS.items()]
    if not a.no_pdf:
        to_pdf(paths)
    for p in sorted(OUT.iterdir()):
        print(f"{p.name}  {p.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main()
