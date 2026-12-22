"""
The public content pages as published text (phase 2 of the site plan).

Honest by rule: only eBay is available and tested today, further platforms
are in preparation and are never shown as available. No invented numbers,
quotes or promises. {{operator_*}} is filled in when a page is shown
(see operator_service).
"""

ABOUT = """<h1>Über uns</h1>
<p>NettoDesk ist eine Software für gewerbliche eBay-Verkäufer in Deutschland. Sie bringt
Bestellungen, Produkte, Lagerbestand, Versandetiketten, Rechnungen und den echten Gewinn
pro Artikel an einem Ort zusammen – statt Tabellen, einzelnen Ausdrucken und Rätselraten,
was am Ende wirklich übrig bleibt.</p>
<h2>Was NettoDesk heute kann</h2>
<ul>
<li>eBay-Konten verbinden und Bestellungen automatisch abgleichen – auch mehrere eBay-Shops.</li>
<li>Versandetiketten drucken: automatisch mit dem NettoDesk-Print-Agent oder direkt im Browser.</li>
<li>Den Nettogewinn pro Bestellung und Artikel sehen, nach Plattformgebühren, Versand und Einkaufspreis.</li>
<li>Produkte und Lagerbestand zentral pflegen, Käufernachrichten beantworten, Retouren verwalten.</li>
<li>Rechnungen und Buchhaltungsunterlagen erstellen, inklusive Exporten für die Steuer.</li>
<li>Produkte und Mitbewerber auf eBay beobachten.</li>
</ul>
<h2>Ehrlich gesagt</h2>
<p>Verfügbar und im echten Einsatz getestet ist heute die eBay-Anbindung. Weitere Plattformen
wie Amazon und Shopify sind in Vorbereitung und werden erst angeboten, wenn sie mit echten
Konten getestet sind. Was es gibt und was nicht, steht auf der Seite
<a href="integrations.html">Integrationen</a>.</p>
<p>NettoDesk richtet sich an Unternehmer. Die Preise stehen auf der
<a href="pricing.html">Preisseite</a>: ein kostenloser Plan mit 30 Bestellungen im Monat und
ein kostenpflichtiger Plan ohne Gebühr pro Bestellung.</p>
<p>Fragen oder Anregungen? Schreib uns über die <a href="contact.html">Kontaktseite</a>.</p>
"""

CONTACT = """<h1>Kontakt</h1>
<p>Wir helfen dir gerne weiter – am schnellsten per E-Mail.</p>
<p>E-Mail: {{operator_email}}{{#phone}}<br>
Telefon: {{operator_phone}}{{/phone}}</p>
<h2>Damit wir dir schnell helfen können</h2>
<ul>
<li>Schreib dazu, welche Seite oder Funktion betroffen ist.</li>
<li>Bei Bestellungen: die Bestellnummer hilft uns, sie zu finden. Passwörter brauchen wir nie.</li>
<li>Bei Druckproblemen: welcher Drucker, welches Etikettenformat und ob der Print-Agent läuft.</li>
</ul>
<h2>Vielleicht hilft dir das schon weiter</h2>
<ul>
<li><a href="faq.html">Häufige Fragen</a> – Antworten auf die häufigsten Fragen.</li>
<li><a href="help.html">Hilfe-Center</a> – erste Schritte und Hilfe bei Problemen.</li>
<li><a href="status.html">Systemstatus</a> – ob NettoDesk gerade erreichbar ist.</li>
</ul>
<p>Alle Anbieterangaben findest du im <a href="impressum.html">Impressum</a>.</p>
"""

FAQ = """<h1>Häufige Fragen</h1>
<h2>Wie verbinde ich mein eBay-Konto?</h2>
<p>Nach der Registrierung gehst du im Dashboard auf „Mit eBay verbinden“ und meldest dich
sicher über eBay an. Dein eBay-Passwort gibst du nur bei eBay ein, nie bei NettoDesk.
Danach werden deine Bestellungen automatisch abgeglichen. Auch mehrere eBay-Shops lassen
sich verbinden.</p>
<h2>Welche Plattformen kann ich verbinden?</h2>
<p>Heute eBay. Weitere Plattformen wie Amazon und Shopify sind in Vorbereitung und werden
erst angeboten, wenn sie mit echten Konten getestet sind. Den aktuellen Stand findest du
unter <a href="integrations.html">Integrationen</a>.</p>
<h2>Wie drucke ich ein Versandetikett?</h2>
<p>Öffne eine Bestellung unter „Bestellungen“ und klicke auf „Etikett drucken“. Mit dem
NettoDesk-Print-Agent auf deinem Computer drucken Etiketten auf Wunsch automatisch und
still im Hintergrund; alternativ geht es direkt im Browser. Das Etikettenformat stellst du
einmal in den Einstellungen ein.</p>
<h2>Wie sehe ich meinen echten Gewinn?</h2>
<p>Trage einmal pro Artikel deinen Einkaufspreis ein. NettoDesk zieht Plattformgebühren,
Versandkosten und Einkaufspreis vom Verkaufspreis ab und zeigt dir den Nettogewinn pro
Bestellung und Artikel – täglich, wöchentlich und monatlich. Verlustbringer werden
markiert, nicht versteckt.</p>
<h2>Was kostet NettoDesk?</h2>
<p>Der kostenlose Plan umfasst 30 Bestellungen pro Monat und erneuert sich jeden Monat.
Der kostenpflichtige Plan ist offen für alle Funktionen und kostet derzeit als
Einführungspreis 9,99 € im Monat; der reguläre Preis beträgt 19,99 €. Die ersten
100 Abonnenten behalten 9,99 €, solange ihr Abo läuft. Es gibt keine Gebühr pro
Bestellung. Alle Details stehen auf der <a href="pricing.html">Preisseite</a>.</p>
<h2>Kann ich monatlich kündigen?</h2>
<p>Ja. Der Vertrag kann jederzeit zum Ende der laufenden monatlichen Abrechnungsperiode
gekündigt werden. Der kostenlose Plan geht nie automatisch in eine Zahlungspflicht über.</p>
<h2>Für wen ist NettoDesk?</h2>
<p>Für Unternehmer im Sinne des § 14 BGB, also gewerbliche Verkäufer. Bei der
Registrierung bestätigst du das.</p>
<h2>Was passiert mit meinen Daten und den Daten meiner Käufer?</h2>
<p>Deine Daten bleiben deine Daten. Für personenbezogene Daten, die NettoDesk in deinem
Auftrag verarbeitet, gilt der <a href="avv.html">Vertrag zur Auftragsverarbeitung</a>;
im Übrigen gilt die <a href="privacy.html">Datenschutzerklärung</a>.</p>
<h2>Ich habe eine andere Frage.</h2>
<p>Schreib uns über die <a href="contact.html">Kontaktseite</a> – wir helfen dir gerne weiter.</p>
"""

HELP = """<h1>Hilfe-Center</h1>
<h2>Erste Schritte</h2>
<ol>
<li><a href="register.html">Konto anlegen</a> – der kostenlose Plan braucht keine Kreditkarte.</li>
<li>Im Dashboard auf „Mit eBay verbinden“ klicken und sicher über eBay anmelden.</li>
<li>Einkaufspreise pro Artikel eintragen, damit NettoDesk deinen echten Gewinn rechnen kann.</li>
<li>Etikettenformat in den Einstellungen wählen und ein Testetikett drucken.</li>
</ol>
<h2>Wenn etwas nicht klappt</h2>
<ul>
<li><strong>Bestellungen fehlen:</strong> Prüfe, ob die eBay-Verbindung noch aktiv ist, und
starte den Abgleich in den Bestellungen neu.</li>
<li><strong>Etikett druckt nicht:</strong> Läuft der Print-Agent auf deinem Computer? Ist der
richtige Drucker ausgewählt und das Format in den Einstellungen richtig? Ein Testdruck aus
den Einstellungen zeigt, ob der Weg zum Drucker steht. Alternativ kannst du das Etikett im
Browser drucken.</li>
<li><strong>Gewinn wirkt falsch:</strong> Meist fehlt der Einkaufspreis am Artikel oder die
Versandkosten sind nicht hinterlegt. Beides kannst du am Produkt nachtragen.</li>
<li><strong>Seite lädt nicht:</strong> Sieh auf der <a href="status.html">Systemstatus-Seite</a>
nach, ob NettoDesk gerade erreichbar ist.</li>
</ul>
<h2>Mehr Antworten</h2>
<ul>
<li><a href="faq.html">Häufige Fragen</a></li>
<li><a href="changelog.html">Änderungsprotokoll</a> – was sich zuletzt geändert hat</li>
<li><a href="contact.html">Kontakt</a> – direkter E-Mail-Support: {{operator_email}}</li>
</ul>
"""

PARTNERS = """<h1>Partnerprogramm</h1>
<p>Das NettoDesk-Partnerprogramm ist <strong>in Vorbereitung</strong>. Eine Anmeldung ist
noch nicht möglich, und es gelten noch keine Konditionen oder Provisionen.</p>
<p>Du berätst eBay-Verkäufer oder betreibst eine Agentur im E-Commerce-Umfeld und möchtest
dabei sein, sobald es startet? Dann schreib uns an {{operator_email}} – wir melden uns,
sobald das Programm steht.</p>
<p>Bereits Partner? Der Zugang zum Partner-Portal steht unter dieser Seite bereit.</p>
"""

STATUS = """<h1>Systemstatus</h1>
<p>Unten siehst du eine Live-Prüfung: Sie fragt direkt beim NettoDesk-Server an, ob er
gerade antwortet. Sie sagt nichts über einzelne Funktionen wie den eBay-Abgleich aus.</p>
<p>Der Server kann nach längerer Inaktivität einige Sekunden zum Aufwachen brauchen.
Wenn etwas nicht funktioniert, schreib uns über die <a href="contact.html">Kontaktseite</a>.</p>
"""

CHANGELOG = """<h1>Änderungsprotokoll</h1>
<h2>Dezember 2026</h2>
<ul>
<li><strong>Neue Preise:</strong> ein kostenloser Plan mit 30 Bestellungen im Monat und ein
kostenpflichtiger Plan zum Einführungspreis von 9,99 € – ohne Gebühr pro Bestellung.
Dazu ein Ersparnis-Rechner auf der <a href="pricing.html">Preisseite</a>.</li>
<li><strong>Preise auf dem Handy:</strong> Der Link zur Preisseite ist jetzt auch oben auf
dem Handy sichtbar, nicht nur unten auf der Seite.</li>
<li><strong>Print-Agent als Programm:</strong> Der NettoDesk-Print-Agent für Windows lässt
sich jetzt wie ein normales Programm installieren, statt als einzelne Datei zu laufen.</li>
<li><strong>Ersatzlieferungen:</strong> Eine Ersatzlieferung lässt sich an der Bestellung
erfassen; Bestand, Warenkosten und Porto werden vom Gewinn abgezogen, ohne neue Rechnung.</li>
<li><strong>Safari repariert:</strong> Die Seiten werden in Safari auf Apple-Geräten wieder
korrekt dargestellt.</li>
<li><strong>Einheitliches Aussehen:</strong> Alle Seiten tragen jetzt dieselbe NettoDesk-Identität
wie das Dashboard.</li>
</ul>
<p>Weitere Marktplatz-Anbindungen sind in Vorbereitung und werden hier angekündigt, sobald
sie mit echten Konten getestet sind.</p>
"""

INTEGRATIONS = """<h1>Integrationen</h1>
<h2>Verfügbar</h2>
<ul>
<li><strong>eBay</strong> – Bestellungen, Produkte, Nachrichten und Retouren über die
offizielle eBay-Anmeldung, auch mit mehreren eBay-Shops.</li>
<li><strong>Etikettendrucker</strong> – über den NettoDesk-Print-Agent auf deinem Computer
oder direkt im Browser, mit deinem eigenen Etikettenformat.</li>
<li><strong>DHL und Deutsche Post</strong> – Versandetiketten und Briefmarken aus NettoDesk
heraus, mit deinen eigenen Verträgen bei den Anbietern.</li>
</ul>
<h2>In Vorbereitung</h2>
<p>Weitere Plattformen wie Amazon, Shopify, Kaufland und TikTok Shop sind in Vorbereitung.
Sie sind noch <strong>nicht verfügbar</strong> und werden erst angeboten, wenn sie mit
echten Konten getestet sind. Ein Starttermin steht noch nicht fest.</p>
<p>Du wünschst dir eine bestimmte Anbindung? Schreib uns an {{operator_email}}.</p>
"""

CAREERS = """<h1>Karriere</h1>
<p>Aktuell sind keine Stellen ausgeschrieben.</p>
<p>Du möchtest trotzdem mit uns sprechen? Schreib uns an {{operator_email}} – gerne mit
ein paar Zeilen zu dir und was dich reizt.</p>
"""

BLOG = """<h1>Blog</h1>
<p>Hier erscheinen künftig Tipps rund um eBay-Verkauf, Versand und Lagerverwaltung sowie
Produkt-Neuigkeiten. Noch ist nichts veröffentlicht.</p>
<p>Was sich zuletzt an NettoDesk geändert hat, steht im
<a href="changelog.html">Änderungsprotokoll</a>.</p>
"""
