# Lotster – raad het jaar

Muziek-tijdlijnspel voor jou en je vrienden, met je eigen Spotify-playlist.

## Starten
Dubbelklik op `start.command`. Er verschijnt een venster met:
- **de link voor je vrienden** (https://…trycloudflare.com, werkt overal ter wereld)
- **het groepswachtwoord** (staat in `wachtwoord.txt`, mag je zelf aanpassen)

Elke keer dat je start krijg je een nieuwe link. Zet die in de groepsapp.
De link werkt zolang je Mac aan staat en het venster open is. Venster dicht = Lotster uit.

## Spelen
1. **Room maken**, plak een Spotify-playlistlink (of upload een CSV-export voor meer dan 100 nummers).
2. Controleer de jaartallen en kies een variant: Original, Pro, Expert of Coöperatief.
3. Vrienden openen de link, vullen naam, wachtwoord en de room-code in bij **Join room** en kiezen een team.
4. Tip: als je niet bij elkaar zit, zet de host de muziek aan en deelt het geluid via een (video)call,
   of iedereen zet bij Host-opties/het afspeelknopje de muziek op het eigen apparaat aan.

## Op je eigen domein / hosting zetten
Lotster is een klein Python-programma dat blijft draaien (geen losse HTML-site). Je hosting moet dus
**Python 3.9+** kunnen draaien als doorlopend proces (VPS, Render, Railway, Fly.io, cPanel "Setup Python App", …).
Gewone PHP-webhosting is niet genoeg.

1. Pak de zip uit op de server.
2. Start met: `python3 server.py` (de poort komt uit de omgevingsvariabele `PORT`, standaard 8000).
3. Wachtwoord: staat in `wachtwoord.txt`, of zet de omgevingsvariabele `LOTSTER_PASSWORD`.
4. Optioneel: zet `PUBLIC_URL=https://jouwdomein.nl` zodat de lobby de juiste link toont.
5. Koppel je domein of subdomein aan de app (bij een VPS via een reverse proxy zoals Caddy of nginx).
