# מבזקונים

A personal news-flash reader inspired by the old Android app. It's a web app:
open it in Chrome on your phone and choose **Add to Home screen**.

## How it works
- `scripts/fetch_feeds.py` collects every source in `sources.json` and writes `data/feeds.json`.
  Each source tries the site's own RSS feed first. If that fails, it uses a Google News feed for that site.
- `.github/workflows/update-feeds.yml` runs the script and publishes the site to GitHub Pages.
  It is started every few minutes by cron-job.org (GitHub's own schedule is a backup).
  `data/feeds.json` is generated on each run and is not stored in the repo.
- `index.html` (served by GitHub Pages) shows the news: categories, per-site filters, search,
  saved articles, sharing, dark mode, text size, and turning sources on or off.

## Add or change a source
Edit `sources.json`. Set `url` to the site's RSS address, and/or set `fallback` to the site's domain
to use Google News. The next run picks up the change.
Set `lang` for a source that isn't in Hebrew (`"en"`, `"de"`), and `name_en` for a Hebrew name.
`fresh_hours` makes a source skip its own feed when its newest article is older than that, and use
the Google News fallback instead (ynetnews' own feed, which has pictures, sometimes stops updating).
`page_img` takes each article's picture from its page (the og:image preview tag) when the feed has
none, e.g. JNS. Pictures already found are reused from the published feeds.json.

## English
Settings → Language switches the app to English, left to right. In English the app shows the
non-Hebrew sources: the English-language Israeli sites (marked `"ui": "en"`, hidden in Hebrew), and
others such as Formula 1, Yahoo and Blick. "Also show Hebrew sources" adds the Hebrew ones; their
headlines stay in Hebrew and their articles open through Google Translate.
Tabs and topics take their English names from `name_en`. Topic keywords (`kw`) hold both Hebrew and
English words. A tab with no source in the current language (weather, in English) is hidden.
