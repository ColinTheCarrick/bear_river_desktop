# Bear River Expedition

Tkinter desktop app for exploring USGS stream gages in the Bear River basin.

## Run

Use Python 3.10 or newer with Tk installed. Install the app dependencies, then launch:

```powershell
python -m pip install -r requirements.txt
python app.py
```

The app downloads basin sites, flow observations, and watershed geometry from USGS when it opens. The map uses OpenStreetMap tiles. An internet connection is required for live data and map tiles.

Select a gage from the map or list to view current flow, annual statistics, and a daily hydrograph. The lower panel provides custom date ranges, runoff playback, and same-river comparisons. A downstream pair is eligible only when it shares a valid daily observation date with the selected upstream gage in the current range.

Use the toolbar below either hydrograph to pan, zoom, save the figure as an image, or return to the full date range with Home.

Click **Export CSV** on the daily hydrograph or comparison panel to save its daily flows for the full applied date range. The file opens in Excel and contains the date, USGS gage ID, discharge in CFS, and approval status. Missing readings stay blank.

## USGS request limits

If USGS limits requests, the app shows when you can use **Refresh** again. A personal [USGS API key](https://api.waterdata.usgs.gov/signup/) gives you a higher request limit. To use one, enter it at the PowerShell prompt below and start the app from that same window. The key applies to that PowerShell session and programs it starts.

```powershell
$usgsKeyInput = Read-Host 'USGS API key' -AsSecureString
$env:USGS_API_KEY = [System.Net.NetworkCredential]::new('', $usgsKeyInput).Password
python app.py
```
