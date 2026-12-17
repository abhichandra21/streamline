---
title: Watchlist and Searches
description: Keep titles for later, and go back to past searches.
---

## Watchlist

**Save** a title from any page and it goes to the **Watchlist**.
**Add title** on the Watchlist adds a show or film by hand. If the name matches more than one title, you pick the right one, the same way as **Add watched** in the Archive.

![Watchlist with five saved titles](../../../assets/screenshots/watchlist.jpg)

Each card shows the rating, genres, where it streams, and links to TMDB and IMDb.
When Plex is set up and the title is in your Plex library, your Plex server's name (for example "Metroplex") is listed first among where it streams.
**Mark as watched** moves a title to your archive; **Won't watch** removes it and keeps it out of recommendations.
**Export CSV** downloads the list.

### Send to Radarr or Sonarr

With a Radarr or Sonarr address and API key saved under **Settings > Keys**, each card gets a **Send to Radarr** button on a film or **Send to Sonarr** on a show.
It adds the title monitored (every season, for a show) and starts the search.
The button is filled when the title is not on your streaming services and outlined when it is.
If the title is already in Radarr or Sonarr, the card says so instead of adding it again. A failure shows its reason on the card with **Try again**.
The card remembers the send: after a reload it says, for example, "Sent to Radarr on Dec 12" with a link to the title there, and has no Send button.
A sent title stays on the watchlist until you mark it watched.

Under **Settings > Radarr and Sonarr**, **Test connection** checks the saved address and key and fills in that service's root folders and quality profiles. Pick where each one puts its downloads, or leave it on the first one.

## Searches

**Searches** keeps your recent searches and Mood Match runs with their results, so you can come back to them.
Expand one to see its results and act on them, **Re-search** to run it again, or **Delete** it.
Deleted searches still count toward "don't show me this again".
