# Bear River Expedition

## Purpose
This is a Python desktop application built with Tkinter for exploring and comparing historical and current USGS stream gage data in the Bear River basin, which drains parts of Utah, Idaho, and Wyoming into the Great Salt Lake. The application will show the basin boundary from the USGS Watershed Boundary Dataset (HUC 1601) and load gage locations from the USGS Water Data API when it opens. Selecting a gage shows its information and hydrograph. The interface runs in a desktop window, with Tkinter providing the application controls and layout.

## Inputs
- A filter to show gages that have reported flow recently, historical gages, or both. Show recently reporting gages by default; let users turn on historical gages.
- A slider date range for a hydrograph, such as the past year or a custom range. Add a year selector using a selected calandar year, but the current year is not included.
- Each hydrograph has an embedded Matplotlib navigation toolbar. Use it to pan, zoom, return to the full view with Home, and save the plotted figure as an image.
- Each loaded hydrograph has an Export CSV button that prompts for a filename and destination.
- A drop down list of the gages for the user to select one or more gages to compare.
- A playback slider to replay daily flows through the spring runoff season.
- Let the user select two gages on the same river for an upstream/downstream hydrograph comparison.
- Show the map in the desktop window alongside the Tkinter controls. The map component must support the basin boundary, gage markers, marker status colors, and gage selection.

## Input and Data Handling
- Restrict date and year controls to supported values. Do not allow a date range whose start is after its end; show a clear message if a requested period has no available data.
- Only allow gages and years available from the app's data sources. Ignore duplicate gage selections.
- For a gage comparison, offer downstream candidates only when both gages have valid daily mean discharge on at least one shared date within the selected hydrograph range. Recheck when the upstream gage or date range changes; report a failed availability request separately from no matching data and allow retry.
- Exclude missing or invalid daily flow values from calculations. Never treat missing data as zero or interpolate it; show gaps in the hydrograph. Report the number of valid days used; if fewer than 300 days are available for a year's mean, show "Insufficient data" and do not show a mean.
- Treat zero flow as a valid measurement. If a gage has no valid latest reading, show "No valid reading" rather than zero or a stale value.
- If a historical median is zero, classify zero flow as normal and positive flow as well above normal; if there is not enough historical data to calculate a median, mark the status unavailable.
- If a USGS data request fails, times out, or returns unusable data, show a clear "Data unavailable" message and allow the user to retry. Keep other map and gage information usable where possible.

## Calculations
- Calendar years contain 365 days, or 366 in leap years.
- Latest flow: Find the most recent valid reading for each gage and show its measurement date and time. Units are in CFS. The provisional readings do count, but if the gage has no valid reading display an "No valid reading" message.
- Mean annual flow: Calculate the average of the valid daily flow values for the selected year. Units are in CFS. Mean uses daily mean discharge values. Zero-flow days do count, but are marked as zero. The minimum day threshold is 300 days of the year, and report the coverage.
- For marker status, compare the latest available daily mean flow with the median daily mean flow for the same calendar date across prior years. Require at least five historical values for the comparison. Classify flow as well below normal if it is less than 75% of the median, normal if it is from 75% through 125% of the median, and well above normal if it is greater than 125% of the median. If the median is zero, classify zero flow as normal and positive flow as well above normal. If fewer than five historical values are available, mark the status unavailable.
- Spring runoff replay covers April 1 through June 30 for a selected completed year. Each slider step uses that date's daily mean flow and same-calendar-date historical median to recolor recently reporting gages. Missing daily values or insufficient historical samples are unavailable rather than zero. Cache the season after it loads so playback does not request the same data on every step, and provide a way to restore current marker classifications.
- For a selected upstream/downstream pair on the same river, match the river using the USGS monitoring-location name and order the pair by drainage area, with the smaller drainage area treated as upstream. Align both daily-mean hydrographs on the main hydrograph's selected date range and a shared CFS scale. Treat each gage's highest valid daily mean within that range as the corresponding peak and calculate the elapsed whole days between those peak dates. If the downstream maximum occurs first, report that result and direct the user to narrow the range to one runoff event rather than reporting it as downstream travel time.

## Outputs
- A desktop map view showing the Bear River basin boundary (USGS Watershed Boundary Dataset HUC 1601) and markers for gages. Load gage locations from the [USGS Water Data API](https://api.waterdata.usgs.gov/docs/ogcapi/) when the application opens. The basin includes more than 300 stream sites; show the roughly two dozen gages that have reported flow recently by default, with a control to show historical gages.
- Clicking a gage shows its name, site number, drainage area, most recent flow in CFS, the date and time the reading was observed, whether it is provisional, and a link to its USGS page.
- Show when the app last refreshed data.
- The gage detail view includes an embedded Matplotlib hydrograph of daily mean flow in CFS. It defaults to the past year and uses the date range applied by the user.
- Color each gage marker by how its latest available daily mean flow compares with the historical median for that calendar date: well below normal, normal, or well above normal. Provide a legend, and indicate when status is unavailable.
- Provide a slider that steps through daily flows across the spring runoff season and updates the map to replay how flows change over the season.
- For two selected gages on the same river, show their upstream and downstream hydrographs in one embedded Matplotlib plot on shared date and CFS axes. Identify both gages in the legend, show missing days as gaps, and report both peak dates and the time between them.
- Export daily mean flows for the selected gage or pair over the full applied date range. The CSV opens in Excel and contains one row per date per gage, with columns for date, USGS gage ID, discharge in CFS, and approval status. Leave discharge and approval blank where a daily observation is missing. Write measured zero as a number.
- If coverage is below 300 valid days, display "Insufficient data."
## Look and feel
Use clear, accessible marker colors for flow status that fit the cool earth-tone palette and remain easy to distinguish.
Clean and professional, like a commercial engineering desktop app, with white cards, one accent color, and an example already loaded when the window opens. Use a smooth, relaxing interface with cool earth colors to match the idea of flowing water. Include a cartoon logo based on a part of the river as the application title logo.

## Validation
- Part 1 - Latest flow and drainage area: For each gage below, compare the app's latest flow and drainage area with its USGS Water Data page. Check the app and USGS page at approximately the same time, and record the check time because flow can change. Use CFS for flow and treat drainage areas as matching if they agree at the displayed precision.
  - Gage 10011500 - 172 square miles
  - Gage 10092700 - 4,884 square miles
  - Gage 10102250 - 5,193 square miles
- Part 2 - Mean annual flow: For gage 10011500, calculate the mean of the valid daily mean flows from January 1 through December 31, 2025. Confirm coverage meets the app's 300-day minimum. The reference value is 141.1268493 CFS, so the app should display 141 CFS when rounded to three significant figures.
- Part 3 - New map and comparison features: Confirm marker categories match the same-date historical median calculation, the spring runoff slider updates flows in date order, and a same-river upstream/downstream pair displays aligned hydrographs with the correct time between peaks.
- Part 4 - Hydrograph controls: In both plots, zoom in, pan, and use Home to restore the full date range. Save each figure as a PNG and confirm it contains labeled axes and the expected series. Check that a missing day creates a gap and a day with zero flow appears at zero CFS.
- Part 5 - CSV export: Export a single gage and an upstream/downstream comparison. Confirm the files cover the applied date range, contain the correct gage IDs and approval statuses, and distinguish blank missing readings from numeric zero. Zoom into a plot and confirm that its CSV still covers the full applied range.
## Out of scope
- Flow forecasts and operational alerts.
- Gages outside the bear river basin.
- The older waterservices.usgs.gov service is being shut down during the 2026–27 school year, so don't use it.


