# Catalyst Fast Radar 1.0

Regelbasierter Aktienscreener auf Basis des ursprünglichen SEC-Prototyps. Python 3.10+ und die Standardbibliothek genügen. Der Radar hat keine Broker-Anbindung und verwendet keine kostenpflichtige API.

## Lokal prüfen

Im Projektordner ausführen:

```sh
python -m unittest -v
python radar.py --probe
python radar.py
```

Der Probe-Modus ruft die Quellen ab und meldet verarbeitete Einträge sowie Fehler pro Quelle. Er schreibt keinen Status und sendet keine Nachrichten. Für den SEC-Abruf muss `SEC_USER_AGENT` als Umgebungsvariable gesetzt sein. Verwende einen Projektnamen gefolgt von einer erreichbaren Kontaktadresse, möglichst einer Funktionsadresse. Der erste reguläre Lauf baut für jede erfolgreiche Quelle eine Ausgangsbasis ohne Rückmeldungen zu bereits sichtbaren Ereignissen auf.

## GitHub Actions

1. Lege ein separates öffentliches Repository an und übertrage das Projekt inklusive `.github/workflows/` in den Standardbranch. Verwende eine GitHub-Noreply-Adresse für eigene Commits. Die mitgelieferten Standard-Runner sind für öffentliche Repositories kostenlos. Beide Jobs überspringen Repositories, die GitHub nicht als öffentlich meldet.
2. Lege in **Settings → Secrets and variables → Actions** das Repository-Secret `SEC_USER_AGENT` mit Projektname und erreichbarer Kontaktadresse an. Der Kontakt wird im HTTP-Header an die SEC gesendet. Speichere ihn ausschließlich als Secret.
3. Starte unter **Actions → Fast Radar → Run workflow** zuerst mit aktiviertem **Probe**. Erwarte einen erfolgreichen Lauf für jede konfigurierte Quelle. Starte danach einmal ohne Probe und prüfe den Commit mit `state.json`. Das Workflow-Token benötigt nur für diesen Job Schreibzugriff auf Inhalte. Regeln für den Standardbranch müssen den Status-Commit zulassen.
4. Der kostenlose Cloudflare-Worker `fast-radar-scheduler` startet den Workflow auf `main` alle fünf Minuten über `workflow_dispatch`. Der Standard-Runner benötigt keinen eingeschalteten eigenen Rechner. Manuelle Starts über **Run workflow** bleiben verfügbar.
5. Der Workflow zeigt im Jobbericht neue Signale oberhalb der Schwelle an. Die gleichen Angaben können nach erfolgreicher Speicherung an Discord gesendet werden.

## Cloudflare-Zeitgeber

Der Worker-Code steht in `cloudflare/worker.mjs`. In Cloudflare Workers Free ist für die Produktionsumgebung der Cron-Trigger `*/5 * * * *` eingerichtet. Mit `RADAR_MODE=live` startet er reguläre Scans. Ohne die Einstellung prüft er nur die Datenquellen.

Der Worker benötigt das verschlüsselte Cloudflare-Secret `GITHUB_ACTIONS_TOKEN`. Verwende dafür einen Fine-grained GitHub-Token, der ausschließlich auf dieses Repository beschränkt ist und **Actions → Read and write** hat. Hinterlege einen neuen Token vor Ablauf des aktuellen. In **Cloudflare → Observability** steht zu angenommenen Starts die GitHub-Lauf-ID. GitHub zeigt die Cloudflare-Starts als `workflow_dispatch` an.

## Discord-Benachrichtigungen

1. Erstelle in einem Discord-Textkanal unter **Kanal bearbeiten → Integrationen → Webhooks** einen Webhook und kopiere seine URL. Aktiviere in der Discord-App **Alle Nachrichten** für den Kanal, wenn du Handy-Push für jeden Treffer möchtest. [Discord-Webhooks](https://support.discord.com/hc/en-us/articles/228383668-Intro-to-Webhooks) · [Discord-Benachrichtigungen](https://support.discord.com/hc/en-us/articles/218892547--Mobile-Notifications-Settings-101)
2. Lege in GitHub unter **Settings → Secrets and variables → Actions** das Repository-Secret `DISCORD_WEBHOOK_URL` an. Füge die komplette URL dort ein. Die URL ermöglicht das Posten im Kanal und gehört ausschließlich ins Secret.
3. Aktiviere unter **Actions → Fast Radar → Run workflow** die Option **Eine gekennzeichnete Testnachricht an Discord senden**. Wähle unter **Art der Discord-Testnachricht** `source` für einen simulierten Quellenalarm oder `market` für einen fiktiven Treffer. Der Testmodus arbeitet mit simulierten Daten und verändert weder die Heartbeats noch das Signalregister. Discord bestätigt die Annahme der Nachricht, und der Lauf meldet einen Fehler, wenn die Bestätigung ausbleibt.

Bei Marktereignissen sendet der Radar ausschließlich neue Signale oberhalb der Schwelle. Die Nachricht enthält Ticker, Ereignisart, Score, Einstufung und den Link zum GitHub-Lauf. Ohne Discord-Secret kann die bestehende Telegram-Anbindung über `TELEGRAM_BOT_TOKEN` und `TELEGRAM_CHAT_ID` verwendet werden. Bei einem Versandfehler bleibt der Treffer im GitHub-Bericht gespeichert und der Schritt meldet den Fehler.

## Quellenüberwachung

Jeder reguläre Radar-Lauf schreibt pro Quelle in `state.json` den letzten Abrufversuch, dessen Ergebnis und den letzten erfolgreichen Abruf. Eine gültige Antwort mit null Meldungen zählt als Erfolg. Bei SEC Form 4 zählt ein Fehler beim Abruf benötigter Details als unvollständiger Quellenabruf. Ein turnusbedingt übersprungener USAspending-Abruf verändert den Zeitstempel nicht.

Die Fristen stehen in `config.json` unter `source_outage_hours`. Standard sind **2 Stunden**, für das täglich abgefragte USAspending **26 Stunden**. Die Frist beginnt mit dem letzten Erfolg oder mit dem ersten überwachten Versuch, wenn die Quelle noch nie erreichbar war. Sobald eine Frist abläuft, sendet der Workflow einen **Quellenalarm** über den bestehenden Discord-Webhook. Er wiederholt einen bestätigten Alarm erst nach zwischenzeitlich erfolgreichem Abruf. Wenn die Zustellung fehlschlägt, versucht der nächste reguläre Lauf sie erneut. Quellenalarme lösen keine ChatGPT-Sofortanalyse aus. Der Alarmversand benötigt einen laufenden GitHub-Workflow und eine erreichbare Discord-Schnittstelle.

## Sofortanalyse in ChatGPT

Nach einem erfolgreichen Radar-Checkpoint aktualisiert der Workflow bei neuen Treffern den Entwurfs-Pull-Request [Fast Radar signal handoff](https://github.com/oskarklenke-a11y/catalyst-fast-radar/pull/1). Die Übergabedatei enthält nur gehashte Ereignis-IDs und den Git-Stand der zugehörigen Signale. Lass den Entwurf geöffnet und führe ihn nicht mit dem Standardbranch zusammen. Der Radar verwendet für die Übertragung das GitHub-Workflow-Token.

Die separate ChatGPT-Aufgabe für diesen Pull Request verwendet dessen Commit-Updates, um die Originalquellen der Kandidaten zu prüfen und eine eigene vertiefte Bewertung zu senden. GitHub und ChatGPT können Ereignisse verzögern oder bündeln. Mit **Actions → Fast Radar → Run workflow → Übergabe an ChatGPT ohne Marktsignal testen** prüfst du den Transport mit einer gekennzeichneten Testnachricht. Die Einstellung löst keinen Markt-Scan und keinen Discord-Test aus. Der reguläre stündliche Screener bleibt unabhängig davon aktiv.

## Erweiterung vom 29.12.2026

- Die Ticker, CIKs und Börsengruppen stammen aus dem [SEC-Verzeichnis](https://www.sec.gov/files/company_tickers_exchange.json). Die 15 bisherigen Werte bleiben aktiv. Bei 110 Ergänzungen zählen nur Meldungen ab dem in config.json hinterlegten UTC-Stichtag. Kein rückwirkender Versand. Keine Änderung der Scores.
- Der Worker prüft die Zuordnung nach dem Scan einmal täglich. Die nächste Runde pausiert bei bestätigten Widersprüchen betroffene Symbole, ohne sie automatisch umzubenennen. Ein unvollständiges Verzeichnis ersetzt keine gültige Zuordnung. Status und Prüfuhrzeit stehen in state.json unter universe. Bei Ausfall erneuter Versuch in der nächsten UTC-Stunde. Nach Änderungen der Liste universe.revision erhöhen und den Stichtag sowie existing prüfen.
- Meldungen aus einem begrenzten Feed können trotz Aufnahme eines Tickers fehlen. Eine CIK-Zuordnung bestätigt die Identität, keine vollständige Einzelabfrage sämtlicher Filings. Bei Vergaben wird der Empfängername mit hinterlegten juristischen Namen abgeglichen. Nicht einzeln erfasste Tochtergesellschaften können fehlen.
- Bei eindeutigen einzelnen direkten Form-4-Käufen (P/A) ist ownership.increase_pct der Zuwachs bezogen auf den vorherigen direkten Bestand der gemeldeten Aktienklasse. Bei vorherigem Bestand null wird keine Prozentangabe gemacht. Mehrere Transaktionen, mehrere Meldepflichtige, indirekte oder nicht eindeutige Bestände bleiben ohne Quote. Das Merkmal beeinflusst weder die Punkte noch die Alarmschwelle. Originale, Fußnoten und mögliche Handelspläne gesondert prüfen.

### Unabhängige Stichprobe

An Werktagen (Mo–Fr) ab 12 UTC liest der Radar nach dem laufenden Scan höchstens einen SEC-Tagesindex für denselben Wochentag der Vorwoche. In `review_samples` stehen die Anzahl der gültigen 8-K/6-K je Gruppe und jeweils höchstens eine Referenz innerhalb und außerhalb der heutigen CIK-Liste. Für die Auswahl zählt der kleinste SHA-256-Wert aus Datum, CIK und Accession in dieser Reihenfolge, getrennt durch Doppelpunkte. Die Auswahl ist unabhängig von Kursentwicklung, Radar-Regeln und früheren Alarmen. Es bleiben höchstens 30 Stichprobentage gespeichert. Der Status `unavailable` bedeutet, dass der Index fehlt oder nicht validiert werden konnte.

Erst nach Prüfung von Original und damaliger Abdeckung lässt sich ein Fund als verpasst einstufen. Nachträgliche Korrekturen von SEC-Dokumenten sind möglich. Die Stichprobe erzeugt weder Warnungen noch Simulationen oder Änderungen der Signale. Aus ihr lässt sich keine Trefferquote für den Gesamtmarkt ableiten.

## Wiederanlauf und Diagnose

- Bei jeder regulären Ausführung zählt `feed_hours` für die letzten sieben Tage die tatsächlich versuchten Feedabrufe pro UTC-Stunde, getrennt nach Erfolg und Fehler. Die erste und letzte Minute mit Sekunden beziehen sich auf den jeweiligen Scanstart. Es gibt keine nachträglich erfundenen Zeitfenster. Ein Abruf belegt keine inhaltliche Prüfung oder Handelbarkeit.
- Aus dem Feed gerollte 8-K und Form 4 lassen sich über validierte SEC-Nummern erneut prüfen. Maximal drei 8-K und vier Form-4-Detailprüfungen pro Lauf, drei Fehlversuche je Eintrag. Neue Abrufe enden nach einem Zeitbudget von 205 Sekunden. Originalzeit und Alter bleiben erhalten. Abgelaufene Versuche erscheinen als `detail_expired`.
- Nach erfolgreicher Tagesprüfung der Emittentenliste vergleicht der Radar pro Lauf höchstens einen aktiven Emittenten mit dem [offiziellen SEC-Meldungsarchiv](https://www.sec.gov/search-filings/edgar-application-programming-interfaces). Grundlage sind die letzten sieben Tage für die in `coverage_audit.FORMS` festgelegten Formulare. Älteste Prüfung zuerst, Abstand mindestens zehn Stunden je Emittent. Derselbe SEC-Kontakt und dasselbe Anfragelimit gelten für beide SEC-Hosts. Bei einer Sperre wird diese Zusatzprüfung ausgesetzt.
- `filing_audit.checked` enthält die letzte erfolgreiche Sichtung je Symbol. `failed` enthält noch nicht korrigierte Fehlversuche. Unter `review` stehen bis zu 250 unbelegte Zuordnungen nach Accession, teils zusätzliche Formulararten außerhalb der Standardfeeds. Einträge, die der Feed später verarbeitet, fallen wieder heraus. Diese Liste dient nur der Nachprüfung. Sie erzeugt weder verspätete Handelssignale noch Änderungen an Scores oder am Übergabeformat. Die unabhängige Indexstichprobe bleibt getrennt.

## Quellen und Abdeckung

| Quelle | Verarbeitung |
| --- | --- |
| [SEC EDGAR](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data) | 8-K-, 6-K- und Form-4-Atom-Feeds. 8-K-Itemcodes liefern grobe Hinweise. Form 4 zählt nur bei explizitem Transaktionscode P und Erwerbscode A in einer nicht derivativen Transaktion. |
| [NVIDIA Investor Relations](https://investor.nvidia.com/investor-resources/rss/default.aspx) | Beispiel für direkt veröffentlichte Unternehmensmeldungen. Weitere zulässige offizielle HTTPS-RSS-/Atom-Feeds lassen sich pro Ticker in `config.json` ergänzen. |
| [USAspending](https://api.usaspending.gov/docs/endpoints) | Ein täglicher Abruf der ersten 100 gefilterten Vertragsdatensätze ab 10 Mio. USD. Empfänger werden nur über exakte konfigurierte Firmennamen zugeordnet. Vertragsbeginn und erfasste Auftragssumme können sich vom Zeitpunkt und Umfang einer neuen Vergabe unterscheiden. |
| [Business Wire Technology RSS](https://feed.businesswire.com/rss/home/?rss=G1QFDERJXkJeEFpQWg==) | Öffentliche Technologie-Unternehmensnachrichten. Zuordnung nur, wenn der Titel genau eine konfigurierte Firma erkennen lässt. Feed-Texte werden nur flüchtig verarbeitet. |

Die öffentliche Firmenliste in `config.json` enthält 125 verschiedene Emittenten in acht Recherchegruppen (Stand 29.12.2026). Die Gruppen sind keine Anlageempfehlungen. Einträge außerhalb dieser Liste werden verworfen. Ergänze weitere Unternehmen mit Ticker, SEC-CIK und eindeutigen öffentlichen Firmennamen. Stelle bei zusätzlichen Feeds sicher, dass deren Bedingungen die geplante Abruffrequenz und Verarbeitung zulassen.

Pro Host beginnt höchstens ein Abruf pro Sekunde pro Prozess. Der Client setzt Zeit- und Größenlimits und stoppt für den Rest des Laufs bei HTTP 403, 429, 503 oder einer Fehlerantwort mit Retry-After. Der SEC-Gesamtgrenzwert gilt auch über andere Prozesse und Rechner hinweg. GitHub serialisiert geplante und manuelle Scans über dieselbe Concurrency-Gruppe. Andere erfolgreiche Quellen werden bei Teilausfällen weiterverarbeitet. Das Workflow-Ergebnis weist auf Teilausfälle hin.

## Bewertung und Speicherung

Die Regeln erkennen englische Begriffe und SEC-Itemcodes für Fusionen und Übernahmen, größere US-Aufträge, FDA-Zulassungen, strategische Partnerschaften, Finanzierungszusagen, Insiderkäufe, Restrukturierungen, positive Studienendpunkte, Verwässerung und Insolvenzrisiken. Risiken haben bei mehreren Treffern Vorrang. Gerüchte, frühere Ankündigungen und einige Negationen senken die Bewertung oder verhindern einen Treffer.

Der Score addiert Ereignisgewicht, Aktualität, Quellvertrauen und gegebenenfalls das Verhältnis von gemeldeter Auftragssumme zu Marktkapitalisierung. Die Marktkapitalisierung kann als USD-Betrag in `config.json` gepflegt werden. Die Vorgabe ist `null`, damit fehlende Daten als unbekannt behandelt werden. Der Abschlag für unsichere Formulierungen wird getrennt protokolliert. Der Score liegt zwischen 0 und 100 und die Meldeschwelle bei 62. Die Angabe „eingepreist“ ist eine Textheuristik für frühere Ankündigungen. In allen übrigen Fällen bleibt sie unbekannt.

Ein „Bestätigter Katalysator“ ist eine als konkret erkannte Primärquellenmeldung. Der Status ersetzt keine unabhängige Prüfung. Unsichere Quellen oder SEC-Itemcodes ergeben einen „Frühindikator“. Insolvenz, Verwässerung und ähnliche Ereignisse werden als „Risikowarnung“ eingestuft.

`state.json` enthält gehashte Ereigniskennungen, strukturierte Scores und öffentliche Unternehmenssymbole. Der Workflow speichert den Zustand als Git-Commit. Zwei Läufe teilen dadurch dieselbe Duplikaterkennung. IDs und identische normalisierte syndizierte Überschriften werden 45 Tage vorgehalten. Der aktive Status enthält die letzten 1.000 Signale. Git-Historie und Jobberichte bleiben öffentlich. Rohtexte, Personennamen aus Form 4, Quell-URLs aus Meldungen, Secrets und Kursdateien werden nicht veröffentlicht. Nutze das Repo nur für eine öffentliche Beispiel-Firmenliste.

## Paper-Trading und Performance

Der Simulator verarbeitet lokal eine eigene USD-Bid/Ask-Datei mit belegbaren Zeitstempeln. Verwende dafür frei nutzbare Kursdaten oder einen zulässigen Export mit überprüfbarem Anbieterlink. Es gibt keinen eingebauten Kursdownload und keine automatische Paper-Ausführung auf GitHub.

```csv
ticker,timestamp,bid,ask,currency,source
NVDA,2026-12-09T15:15:00Z,100.00,100.10,USD,https://example.com/synthetic
```

Die Beispielzeile ist synthetisch. Ausführen mit `python paper.py quotes.csv`. Der Simulator wählt für bestätigte Katalysatoren das erste Angebot nach der **Erkennung** und nach 24 Stunden Haltedauer das nächste verfügbare Geldkursangebot. Beide Einstiegs- und Ausstiegsfenster enden nach fünf Tagen. Standardannahmen sind 1.000 USD pro unabhängiger Position, ganze Aktien, 1 USD Gebühr und fünf Basispunkte Slippage pro Seite zusätzlich zur Geld-Brief-Spanne. Ausführungen in der Zukunft sind ausgeschlossen. `performance.json` enthält verwendete Kurse, Zeitstempel, Quell-URLs, Modellparameter, offene Fälle und Nettoperformance geschlossener Simulationen. Das Modell bildet weder Portfoliolimits, Börsenkalender, Liquiditätsgrenzen, Markteinfluss, Steuern, Splits noch Dividenden ab. Verwende Kurszeilen aus gewünschten tatsächlichen Handelssitzungen. Die Auswertung reicht so weit zurück wie der verwendete Signalstand und die Kursdatei.

## Grenzen und Prüfstatus

- Fünf Minuten sind ein Sollintervall, kein Echtzeitversprechen. Quellfenster können bei vielen Meldungen überlaufen. USAspending wird zudem aufgrund der amtlichen Veröffentlichungsverzögerung täglich abgefragt.
- Bei 8-K und 6-K prüft der Radar zunächst Überschrift und Feed-Zusammenfassung. Bei neuen zugeordneten 8-K ohne Regel prüft er zusätzlich EX-99.1 auf ausdrücklich vollzogene Kundenabnahmen. Er liest nur eindeutige HTML- oder Textanlagen im passenden SEC-Verzeichnis. Ein allgemeiner Itemcode allein reicht nicht aus. `customer_acceptance` ist ein Frühindikator zur manuellen Prüfung, keine Aussage über einen neuen Auftrag oder bereits verbuchten Umsatz.
- Pro Durchlauf werden höchstens drei solche 8-K geprüft. Bei Abruffehlern folgen bis zu zwei weitere Versuche, solange das ursprüngliche Zeitfenster offen ist. `daily_counts` trennt detail_checked, detail_error und detail_deferred. `detail_retries` nennt wartende Einträge, `rejections` zeigt nach drei Fehlschlägen detail_unavailable. Der normale Feedstatus bestätigt nur den Feedabruf, keine lückenlose Anlagenprüfung. Bei passenden 8-K wird die öffentliche SEC-Accession als Recherchehilfe gespeichert. Bereits verarbeitete Meldungen werden nicht erneut versendet.
- Andere Anlagen, PDF-Dateien, abweichende Formulierungen, semantisch ähnliche Überschriften, fremdsprachige Texte und ungenannte Empfänger können durchfallen. Vergabedaten sind keine vollständige Abdeckung. FDA-Ereignisse werden anhand erkannter Unternehmensmeldungen erfasst.
- GitHub-Runner können durch SEC-IP-Regeln abgewiesen werden. Bei wiederholten HTTP-Fehlern den Scanner pausieren und die Ursache prüfen. Die Software umgeht keine Sperren.
- Synthetische Tests prüfen Auswertung, Form 4, Vergaben, Duplikaterkennung, Teilfehler und simulierte Ausführungskosten. Beim lokalen Live-Probe-Versuch waren die Netzwerkverbindungen zu den drei öffentlichen Nicht-SEC-Quellen gesperrt. EDGAR wurde ohne deklarierten Kontakt übersprungen. Im ersten Cloud-Lauf sind die 12 Tests bestanden, NVIDIA lieferte 20 Meldungen und USAspending antwortete ohne Treffer für die Beispiel-Firmenliste. Der reguläre Cloud-Lauf hat den Checkpoint auf den Standardbranch geschrieben. GlobeNewswire (HTTP 403) und der verlinkte FDA-Feed (HTTP 404) wurden durch Business Wire ersetzt. USAspending war bei einer späteren Probe vorübergehend nicht erreichbar. Nach Einrichtung des SEC-Secrets waren der [Cloud-Live-Probelauf](https://github.com/oskarklenke-a11y/catalyst-fast-radar/actions/runs/48409355256) und der [reguläre Lauf](https://github.com/oskarklenke-a11y/catalyst-fast-radar/actions/runs/48409492625) erfolgreich. EDGAR lieferte je 100 Einträge aus 8-K, 6-K und Form 4. Der reguläre Lauf initialisierte den Checkpoint für alle Quellen. Die Form-4-Detailauswertung und die Unterdrückung von Doppelsignalen sind synthetisch geprüft.
- Die beiden bestehenden ChatGPT-Screener werden unabhängig von diesem Projekt betrieben.

[GitHub Actions – Kosten](https://docs.github.com/en/actions/concepts/billing-and-usage) · [GitHub Actions – Zeitpläne](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule) · [SEC Fair Access](https://www.sec.gov/about/developer-resources)
