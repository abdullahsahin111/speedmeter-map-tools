# speedmeter-map-tools

Builds small offline map and routing pieces (1°×1°) from OpenStreetMap extracts.

- `sirali_uret.py` runs one region at a time: download, build, upload.
- `parca_uret.py` cuts the map (Planetiler) and the road network (Valhalla) into pieces.
- `sira.txt` lists the regions in order.
- `.github/workflows/map-pieces.yml` is started by hand and needs the secrets `R2_ACCOUNT`, `R2_KEY_ID` and `R2_SECRET`.

Map data © OpenStreetMap contributors, ODbL. Extracts: Geofabrik. Water polygons: osmdata.openstreetmap.de.
