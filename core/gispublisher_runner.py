import dataclasses, json, os, re, subprocess, sys, tempfile, pathlib, shutil, time
from qgis.PyQt.QtCore import QObject, QProcess, QProcessEnvironment, pyqtSignal
from qgis.PyQt.QtWidgets import QApplication
from qgis.core import QgsMapLayer, QgsProject
from ..core.dependencies_checker import check_node_gispublisher
from ..core import deploy_progress, layer_export, live_layers, model_discovery, naming, project_manifest, shapefile_io, style_prep, web_options

# Staging dirs created under the OS temp dir per run; never cleaned up automatically
# by the OS, so the plugin sweeps stale ones on its own (see cleanup_old_temp_dirs).
_TEMP_PREFIX = "qgis_gispublisher_"
_TEMP_MAX_AGE_SECONDS = 24 * 60 * 60

_HOST_URL_RE = re.compile(r"https?://[^\s\"'<>]+")


def cleanup_old_temp_dirs():
    """Remove qgis_gispublisher_* staging directories older than a day.

    Called opportunistically (e.g. when the main dialog opens) since nothing else
    removes these after a run finishes.
    """
    base = tempfile.gettempdir()
    now = time.time()
    try:
        entries = os.listdir(base)
    except OSError:
        return

    for name in entries:
        if not name.startswith(_TEMP_PREFIX):
            continue
        path = os.path.join(base, name)
        try:
            if not os.path.isdir(path):
                continue
            age = now - os.path.getmtime(path)
            if age > _TEMP_MAX_AGE_SECONDS:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            continue


def _epsg_number(authid):
    """4326 for "EPSG:4326", else None."""
    head, _, tail = (authid or "").partition(":")
    return int(tail) if head.upper() == "EPSG" and tail.isdigit() else None


def _auth_credentials(source):
    """(user, password) of the QGIS authentication configuration a source names (authcfg=...), or None."""
    authcfg = live_layers.parse_source(source).get("authcfg")
    if not authcfg:
        return None
    try:
        from qgis.core import QgsApplication, QgsAuthMethodConfig
        config = QgsAuthMethodConfig()
        if QgsApplication.authManager().loadAuthenticationConfig(authcfg, config, True):
            values = config.configMap()
            return values.get("username", ""), values.get("password", "")
    except Exception:  # the password manager may be locked or the entry gone: no credentials then
        return None
    return None


def _export_sld(layer, dest_path):
    """Write layer's QGIS symbology as an SLD next to its staged shapefile.

    Returns (ok, message). Any failure is non-fatal to the caller — the generator
    falls back to a random-colour style when no SLD is present, matching today's
    behaviour, so a failed export should be reported but never abort the run.
    """
    try:
        result = layer.saveSldStyle(dest_path)
    except Exception as e:  # pragma: no cover - defensive, binding-version dependent
        return False, str(e)

    # QGIS/SIP has returned this call's Out-parameters in slightly different shapes
    # across versions (a bare bool, or a (message, bool) tuple) — handle both.
    ok = None
    message = ""
    if isinstance(result, tuple):
        for part in result:
            if isinstance(part, bool):
                ok = part
            elif isinstance(part, str):
                message = part
    elif isinstance(result, bool):
        ok = result

    wrote_file = os.path.isfile(dest_path) and os.path.getsize(dest_path) > 0
    if ok is None:
        ok = wrote_file

    if ok and wrote_file:
        return True, ""
    return False, message or "style export failed"


class GISPublisherRunner(QObject):
    """Stages the selected layers/charts/models, then runs the gispublisher CLI.

    Knows nothing about widgets: everything a UI needs is emitted as a signal, so
    the run can outlive any dialog (see core.publish_job.PublishJobManager).

    statusChanged(str)   short human text of what is happening ("Exporting roads...")
    logLine(str)         one line of output/diagnostics for a log view
    progressEvent(dict)  a progress event: the CLI's `@@gp` events, plus this class's
                         own `export`/`stage` steps (same shape, see core.deploy_progress)
    finishedRun(int,bool) exit code and whether the run was cancelled
    """

    statusChanged = pyqtSignal(str)
    logLine = pyqtSignal(str)
    progressEvent = pyqtSignal(dict)
    finishedRun = pyqtSignal(int, bool)

    # Steps this class reports itself, before the CLI's own
    LOCAL_STEPS = (("export", "Export layers"), ("stage", "Stage charts & models"))

    def __init__(self, layers, output_dir, parent=None, chart_folder=None, chart_items=None, model_entries=None, debug=False, target_crs=layer_export.DEFAULT_TARGET_CRS, processing_crs=None, use_project_crs=False, web_settings=None, extra_env=None, editable_layer_ids=None, live_layer_ids=None, deploy_type=None):
        super().__init__(parent)
        self.layers = layers
        self.output_dir = output_dir
        self.target_crs = target_crs
        # Authid (e.g. "EPSG:25829") the generated app should run models in, or None.
        self.processing_crs = processing_crs
        # Ask gispublisher to build the web map in the QGIS project's CRS.
        self.use_project_crs = use_project_crs
        # What the user chose about the app itself (see core.web_options), or None
        self.web_settings = web_settings
        # Layers the web app lets its visitors edit on the map (QGIS layer ids)
        self.editable_layer_ids = set(editable_layer_ids or [])
        # Layers kept as a live PostGIS/WFS source instead of a copy (QGIS layer ids), and where the app goes
        self.live_layer_ids = set(live_layer_ids or [])
        self.deploy_type = deploy_type
        # Environment variables for the CLI process only (credentials: never on disk)
        self.extra_env = dict(extra_env or {})
        self.chart_folder = chart_folder
        # None means "include everything in the folder"; a list restricts to those names.
        self.chart_items = chart_items
        # List of model_discovery.ModelEntry already filtered to the checked ones.
        self.model_entries = model_entries or []
        self.temp_dir = tempfile.mkdtemp(prefix=_TEMP_PREFIX)
        # Chart/model subdirectories are created lazily, only once something is
        # actually staged into them — an empty `models/` folder makes the CLI's
        # own file walk (which treats every subfolder but `output` as a data
        # source) fail once it finds nothing to process there.
        self.charts_temp_dir = os.path.join(self.temp_dir, "charts")
        self.models_temp_dir = os.path.join(self.temp_dir, "models")
        self.process = None
        self.debug = debug
        self.cancelled = False
        self.sld_results = []  # list of (layer_name, ok, message)
        self.export_results = []  # list of (layer_name, ok, message)
        self.manifest_layer_entries = []  # list of project_manifest.build_layer_entry() dicts
        self.group_dir_by_name = {}  # {original QGIS group name: staged dirname}, set by copy_layers_directly
        self.log_lines = []
        self._start_time = None
        self.resulting_host = ""
        self.exit_code = -1
        self._out_buffer = deploy_progress.LineBuffer()
        self._err_buffer = deploy_progress.LineBuffer()

    def _dest_dir_for(self, layer, tree_info, group_dir_by_name):
        """Where `layer`'s staged file(s) belong: a group subdirectory (created
        on first use) if it's inside a QGIS group, else self.temp_dir directly.
        """
        group = tree_info.get(layer.id(), {}).get("group")
        if not group:
            return self.temp_dir
        dest_dir = os.path.join(self.temp_dir, group_dir_by_name[group])
        os.makedirs(dest_dir, exist_ok=True)
        return dest_dir

    def copy_layers_directly(self):
        # Layer-tree position/visibility/group, keyed by QGIS layer id — a
        # property of the tree, not of the layer itself, so it's collected
        # once up front rather than re-derived per layer below. Never raises:
        # a manifest is enrichment, not a requirement (see
        # _write_project_manifest), and an empty dict here just means every
        # manifest_layer_entries entry below falls back to "unknown".
        try:
            tree_info = project_manifest.describe_layer_tree(QgsProject.instance().layerTreeRoot())
        except Exception as e:
            tree_info = {}
            self.log_lines.append(f"[WARN] Could not read QGIS layer tree (group/order info lost): {e}")

        # One staged subdirectory per top-level-or-nested QGIS group (its
        # immediate parent group's name — see describe_layer_tree), so
        # gispublisher's own directory scan (every staged subdirectory except
        # "output" becomes its own CREATE SORTABLE MAP, see main.js's
        # getDirectories) turns each group into its own map for free, with no
        # CLI/DSL change. Group names are collected here, not from self.layers
        # directly, so a group with every one of its layers unselected still
        # gets a stable dirname — irrelevant in practice (nothing would be
        # staged into it) but keeps this deterministic regardless of
        # selection order. An ungrouped layer (tree_info has no "group", or
        # the layer is missing from tree_info entirely) stays directly in
        # self.temp_dir, exactly as before this existed.
        group_names = []
        for layer in self.layers:
            group = tree_info.get(layer.id(), {}).get("group")
            if group and group not in group_names:
                group_names.append(group)
        # Stashed on self, not just a local, so _write_project_manifest (called
        # separately, after this method returns) can write the dirname ->
        # original-group-name reverse lookup into the manifest — see
        # project_manifest.build_manifest's group_dir_by_name param.
        self.group_dir_by_name = naming.assign_group_dirnames(group_names)
        group_dir_by_name = self.group_dir_by_name

        vector_layers = []
        vector_descriptor_by_id = {}
        local_raster_layers = []
        xyz_layers = []
        raster_descriptor_by_id = {}
        wms_requests = []

        for layer in self.layers:
            if layer.type() == QgsMapLayer.LayerType.RasterLayer:
                descriptor = layer_export.describe_raster(layer)
                plan = layer_export.classify_raster(descriptor)
                if plan.kind == layer_export.RASTER_KIND_LOCAL:
                    local_raster_layers.append(layer)
                    raster_descriptor_by_id[layer.id()] = descriptor
                elif plan.kind == layer_export.RASTER_KIND_XYZ:
                    # Staged below, once it has a basename in the shared namespace
                    xyz_layers.append((layer, plan))
                    raster_descriptor_by_id[layer.id()] = descriptor
                    if plan.message:
                        self.log_lines.append(f"[WARN] {layer.name()}: {plan.message}")
                elif plan.kind == layer_export.RASTER_KIND_WMS:
                    wms_requests.append(plan.wms_request)
                    if plan.message:
                        self.log_lines.append(f"[WARN] {layer.name()}: {plan.message}")
                    self.export_results.append((layer.name(), True, ""))
                else:  # RASTER_KIND_REJECTED — every layer gets an export_results
                    # entry, including this one, so a skipped layer is never silently
                    # absent from the run's outcome.
                    self.export_results.append((layer.name(), False, plan.message))
                continue
            if layer.type() == QgsMapLayer.LayerType.VectorLayer:
                vector_layers.append(layer)
                vector_descriptor_by_id[layer.id()] = layer_export.describe_layer(layer)

        # Vector layers and local rasters share ONE staged-basename namespace,
        # computed in the order layers appear in self.layers, so a raster and a
        # vector that would otherwise collide (e.g. "roads.tif" next to "roads.shp")
        # never overwrite each other in the flat temp dir — see
        # naming.assign_staged_basenames.
        xyz_ids = {layer.id() for layer, _plan in xyz_layers}
        basename_candidates = []
        for layer in self.layers:
            descriptor = vector_descriptor_by_id.get(layer.id()) or raster_descriptor_by_id.get(layer.id())
            if descriptor is not None:
                # A tile layer's "source" is a URL template, no use as a file name
                preferred = (
                    descriptor.name
                    if layer.id() in xyz_ids
                    else naming.preferred_basename_from_source(descriptor.name, descriptor.source)
                )
                basename_candidates.append((descriptor.layer_id, preferred))
        basename_by_id = naming.assign_staged_basenames(basename_candidates)

        # Every vector layer is exported through QgsVectorFileWriter (not just the
        # ones that already are shapefiles) so GeoPackage/PostGIS/memory sources
        # become publishable too, CRS is fixed by construction rather than merely
        # warned about, and the plugin — not layer.source() — picks the staged
        # basename, so two layers that would otherwise collide never overwrite each
        # other in the flat temp dir.
        vector_descriptors = [vector_descriptor_by_id[layer.id()] for layer in vector_layers]
        plans = layer_export.plan_exports(vector_descriptors, self.target_crs, basename_by_id=basename_by_id)
        plan_by_id = {plan.layer_id: plan for plan in plans}

        for layer, descriptor in zip(vector_layers, vector_descriptors):
            if self.cancelled:
                return
            # Exporting/writing styles for a layer with many features can take a
            # noticeable moment (QgsVectorFileWriter, SLD export) — repaint the
            # progress dialog and show which layer is being processed instead of
            # leaving the UI thread (and the dialog) looking frozen for the
            # whole staging step.
            self.statusChanged.emit(f"Exporting {layer.name()}...")
            QApplication.processEvents()

            plan = plan_by_id[layer.id()]
            dest_dir = self._dest_dir_for(layer, tree_info, group_dir_by_name)
            if layer.id() in self.live_layer_ids and self._stage_live_layer(layer, descriptor, plan, dest_dir, tree_info):
                continue
            # Labels that are an expression or rules cannot go through the SLD: QGIS works the text
            # out and it is exported as one more (hidden) column that the labels are drawn from
            label_plan = style_prep.plan_labels(layer)
            export_source = style_prep.with_label_field(layer, label_plan) if label_plan else layer
            if export_source is layer:
                label_plan = None
            ok, message = layer_export.export_layer(export_source, plan, dest_dir, self.target_crs)
            self.export_results.append((layer.name(), ok, message))
            if not ok:
                continue
            for code in plan.warnings:
                if code == layer_export.WARN_UNSTYLABLE_RENDERER and style_prep.heatmap_sld(layer, layer.name()):
                    continue
                self.log_lines.append(f"[WARN] {layer.name()}: {code}")

            # See project_manifest.remap_field_aliases: an alias for a field
            # that also needed a DBF-safe rename must be re-keyed to match,
            # or gispublisher would look it up under a name that no longer
            # exists in the staged file.
            field_info = project_manifest.remap_field_keys(descriptor.field_info, plan.rename_map)
            if label_plan is not None:
                # the label text column is for the map only: not in lists, forms, popups or downloads
                field_info = {**field_info, style_prep.LABEL_FIELD: {"hidden": True, "internal": True}}
                if layer.id() in self.editable_layer_ids:
                    self.log_lines.append(
                        f"[STYLE] {layer.name()}: the label text is worked out when publishing, so a feature added or "
                        "changed in the web app keeps its old label (none, if new) until the next publish"
                    )
            manifest_descriptor = dataclasses.replace(
                descriptor,
                field_aliases=project_manifest.remap_field_keys(descriptor.field_aliases, plan.rename_map),
                field_info=field_info,
                display_field=(plan.rename_map or {}).get(descriptor.display_field, descriptor.display_field),
                temporal={k: (plan.rename_map or {}).get(v, v) for k, v in descriptor.temporal.items()},
            )
            entry = project_manifest.build_layer_entry(
                manifest_descriptor, plan.staged_basename, tree_info.get(layer.id())
            )
            self._log_dropped_settings(layer.name(), descriptor)
            if layer.id() in self.editable_layer_ids:
                entry["editable"] = True
            self.manifest_layer_entries.append(entry)

            field_names = list(descriptor.field_names)
            if label_plan is not None:
                field_names.append(style_prep.LABEL_FIELD)  # the DBF has that one column more
            staged_dbf = os.path.join(dest_dir, plan.staged_basename + ".dbf")
            if plan.rename_map and os.path.isfile(staged_dbf):
                shapefile_io.rewrite_dbf_field_names(staged_dbf, field_names, plan.rename_map)

            dest_sld = os.path.join(dest_dir, plan.staged_basename + ".sld")
            # What QGIS's SLD export cannot carry (a heatmap, a gradient fill, a nested ELSE
            # rule, a label expression...) is approximated on a copy of the layer first
            style_notes, sld_ok, sld_message = self._write_style(layer, plan, export_source, label_plan, dest_sld)
            self.sld_results.append((layer.name(), sld_ok, sld_message))
            for note in style_notes:
                self.log_lines.append(f"[STYLE] {layer.name()}: {note}")
            if sld_ok:
                if plan.sld_rename_map:
                    shapefile_io.rewrite_sld_field_references(dest_sld, plan.sld_rename_map)
                shapefile_io.rewrite_unsupported_marks(dest_sld)
                shapefile_io.rewrite_hatches(dest_sld)
                shapefile_io.clamp_graphic_margins(dest_sld)
                shapefile_io.rename_sld_functions(dest_sld)

        for layer in local_raster_layers:
            if self.cancelled:
                return
            self.statusChanged.emit(f"Exporting {layer.name()}...")
            QApplication.processEvents()

            staged_basename = basename_by_id[layer.id()]
            dest_dir = self._dest_dir_for(layer, tree_info, group_dir_by_name)
            descriptor = raster_descriptor_by_id[layer.id()]
            reproject = layer_export.raster_needs_reprojection(descriptor.crs_authid)
            if reproject:
                self.log_lines.append(
                    f"[INFO] {layer.name()}: CRS {descriptor.crs_authid or 'unknown'} isn't an EPSG code "
                    "GeoServer knows; reprojecting the raster to EPSG:4326."
                )
            ok, message = layer_export.export_raster(layer, staged_basename, dest_dir, reproject=reproject)
            self.export_results.append((layer.name(), ok, message))
            if ok:
                self._log_dropped_settings(layer.name(), descriptor)
                self.manifest_layer_entries.append(project_manifest.build_layer_entry(
                    descriptor, staged_basename, tree_info.get(layer.id())
                ))
                # The raster's QGIS style, as an SLD next to it, when its renderer is one
                # GeoServer can apply; otherwise (or if the export fails) GeoServer's own
                # default raster style is used.
                if layer_export.raster_sld_supported(descriptor.renderer_type):
                    dest_sld = os.path.join(dest_dir, staged_basename + ".sld")
                    sld_ok, sld_message = _export_sld(layer, dest_sld)
                    self.sld_results.append((layer.name(), sld_ok, sld_message))

        for layer, plan in xyz_layers:
            if self.cancelled:
                return
            staged_basename = basename_by_id[layer.id()]
            dest_dir = self._dest_dir_for(layer, tree_info, group_dir_by_name)
            descriptor = raster_descriptor_by_id[layer.id()]
            sidecar = layer_export.build_tile_sidecar(plan.tile_request, descriptor.attribution)
            try:
                with open(os.path.join(dest_dir, staged_basename + ".tiles.json"), "w", encoding="utf-8") as f:
                    json.dump(sidecar, f)
                ok, message = True, ""
            except OSError as e:
                ok, message = False, str(e)
            self.export_results.append((layer.name(), ok, message))
            if ok:
                self._log_dropped_settings(layer.name(), descriptor)
                self.manifest_layer_entries.append(project_manifest.build_layer_entry(
                    descriptor, staged_basename, tree_info.get(layer.id())
                ))

        if wms_requests:
            # urls.wms keeps its original bare-URL-per-line shape (deduplicated) so a
            # reader that doesn't understand the sidecar still works exactly as
            # before, publishing every layer the service advertises. urls.wms.json
            # is additive: a reader that looks for it can scope each service down to
            # just the sublayer(s) actually picked; see WmsProcessor.js.
            seen_urls = []
            for request in wms_requests:
                if request["url"] not in seen_urls:
                    seen_urls.append(request["url"])

            wms_file = os.path.join(self.temp_dir, "urls.wms")
            with open(wms_file, "w", encoding="utf-8") as f:
                f.write("\n".join(seen_urls))

            sidecar_file = wms_file + ".json"
            with open(sidecar_file, "w", encoding="utf-8") as f:
                json.dump(wms_requests, f)

    def _write_style(self, layer, plan, export_source, label_plan, dest_sld):
        """Write the SLD of one vector layer. Returns (notes, ok, message)."""
        heatmap = style_prep.heatmap_sld(layer, layer.name(), plan.sld_rename_map)
        if heatmap is not None:
            text, note = heatmap
            try:
                with open(dest_sld, "w", encoding="utf-8") as f:
                    f.write(text)
            except OSError as e:
                return [], False, str(e)
            return [note], True, ""
        with tempfile.TemporaryDirectory(prefix=_TEMP_PREFIX) as image_dir:
            style_layer, notes = style_prep.prepare_vector_layer(export_source, label_plan, image_dir)
            ok, message = _export_sld(style_layer, dest_sld)
            if ok and not shapefile_io.inline_graphics(dest_sld, image_dir):
                style_layer, notes = style_prep.prepare_vector_layer(export_source, label_plan)
                ok, message = _export_sld(style_layer, dest_sld)
        return notes, ok, message

    def _log_dropped_settings(self, layer_name, descriptor):
        """Log the layer's display settings (time, scale range) the app cannot carry."""
        for note in project_manifest.dropped_settings_notes(descriptor):
            self.log_lines.append(f"[STYLE] {layer_name}: {note}")

    def _stage_live_layer(self, layer, descriptor, plan, dest_dir, tree_info):
        """Stage `layer` as a live source (sidecar + style, no data). False when it cannot be one:
        the caller then exports it as a copy like any other layer, after a warning."""
        provider = layer.providerType() if hasattr(layer, "providerType") else ""
        sidecar, reason = live_layers.build_sidecar(
            provider, layer.source(), srid=_epsg_number(descriptor.crs_authid) or 4326,
            credentials=_auth_credentials(layer.source()),
        )
        if sidecar is None:
            self.log_lines.append(f"[WARN] {layer.name()}: not kept live, it is copied instead: {reason}")
            return False
        try:
            with open(os.path.join(dest_dir, plan.staged_basename + ".live.json"), "w", encoding="utf-8") as f:
                json.dump(sidecar, f)
        except OSError as e:
            self.export_results.append((layer.name(), False, str(e)))
            return True
        self.export_results.append((layer.name(), True, ""))
        for warning in live_layers.live_warnings(layer.name(), sidecar, self.deploy_type):
            self.log_lines.append(f"[WARN] {warning}")
        style_layer, style_notes = style_prep.prepare_vector_layer(layer, None)
        dest_sld = os.path.join(dest_dir, plan.staged_basename + ".sld")
        sld_ok, sld_message = _export_sld(style_layer, dest_sld)
        self.sld_results.append((layer.name(), sld_ok, sld_message))
        for note in style_notes:
            self.log_lines.append(f"[STYLE] {layer.name()}: {note}")
        if sld_ok:
            shapefile_io.rewrite_unsupported_marks(dest_sld)
            shapefile_io.rewrite_hatches(dest_sld)
            shapefile_io.clamp_graphic_margins(dest_sld)
            shapefile_io.rename_sld_functions(dest_sld)
        entry = project_manifest.build_layer_entry(descriptor, plan.staged_basename, tree_info.get(layer.id()))
        self._log_dropped_settings(layer.name(), descriptor)
        entry["fields"] = [f for f in entry.get("fields", []) if not f.get("hidden")]
        self.manifest_layer_entries.append(entry)
        self.log_lines.append(
            f"[INFO] {layer.name()}: kept live ({sidecar['kind']}): drawn by the app's map server from the source; "
            "no list, search, download or editing for it, and a label written as an expression is not applied."
        )
        return True

    def copy_chart_folder(self):
        if self.chart_folder and os.path.exists(self.chart_folder):
            self.statusChanged.emit("Staging chart files...")
            for item in os.listdir(self.chart_folder):
                if self.cancelled:
                    return
                if self.chart_items is not None and item not in self.chart_items:
                    continue
                src_path = os.path.join(self.chart_folder, item)
                if not (os.path.isfile(src_path) or os.path.isdir(src_path)):
                    continue
                os.makedirs(self.charts_temp_dir, exist_ok=True)
                dst_path = os.path.join(self.charts_temp_dir, item)
                if os.path.isfile(src_path):
                    shutil.copy2(src_path, dst_path)
                elif os.path.isdir(src_path):
                    shutil.copytree(src_path, dst_path, dirs_exist_ok=True)
                QApplication.processEvents()

    def copy_model_folder(self):
        if self.model_entries:
            self.statusChanged.emit("Staging models...")
        for entry in self.model_entries:
            if self.cancelled:
                return
            dest_path = model_discovery.stage_model(entry, self.models_temp_dir)
            if dest_path is None:
                self.log_lines.append(
                    f"[WARN] Could not stage model '{entry.display_name}' ({entry.source})"
                )
            QApplication.processEvents()

    def _write_project_manifest(self):
        """Stage qgis-project.json (see core.project_manifest and
        gispublisher/src/manifest-util.js) into the root of the temp dir,
        alongside the layers copy_layers_directly() just staged.

        Deliberately never lets a manifest problem abort the run — an older
        gispublisher CLI ignores the file entirely (it isn't a recognized
        geographic extension), and a newer one treats a missing/malformed
        manifest as "nothing extra to apply", so the worst case here is
        exactly today's behaviour, not a broken run.
        """
        try:
            project_info = project_manifest.describe_project()
            if not project_info.get("extent"):
                project_info["extent"] = project_manifest.layers_extent_wgs84(self.layers)
            if self.use_project_crs and project_info.get("extent"):
                project_info["useProjectCrs"] = True
                project_info["extentProjected"] = project_manifest.extent_in_project_crs(project_info["extent"])
            if self.processing_crs:
                project_info["processingCrs"] = self.processing_crs
            project_info.update(web_options.project_info_extras(self.web_settings, self.temp_dir))
            manifest = project_manifest.build_manifest(
                project_info, self.manifest_layer_entries, self.group_dir_by_name
            )
            project_manifest.write_manifest(self.temp_dir, manifest)
        except Exception as e:
            self.log_lines.append(f"[WARN] Could not write QGIS project manifest: {e}")

    def _emit_step(self, step_id, status, detail=""):
        self.progressEvent.emit({"event": "step", "id": step_id, "status": status, "detail": detail})

    def _add_log(self, line):
        self.log_lines.append(line)
        self.logLine.emit(line)

    def start(self, generate=False, config_path=None, gispub_path=None, update_data=False):
        """`gispub_path`, if given, skips check_node_gispublisher()'s own
        find_node()/find_gispublisher() lookup (which can itself spawn a
        blocking npm subprocess) — callers that already resolved it via a
        requirements check (e.g. qgispublisher_dialog's self._gispub_path)
        should always pass it. It's only re-resolved here as a fallback for
        callers that haven't (e.g. tests driving the runner directly).

        `update_data` (a deploy of an app that is already running): the CLI loads the new
        data into it without generating or rebuilding anything.

        Staging runs here, synchronously, on the caller's (GUI) thread — QGIS
        layers can only be read there — repainting between layers. The CLI itself
        is a QProcess and runs in the background."""
        if not generate and not config_path:
            raise ValueError("start() requires either generate=True or a config_path")

        gispub_path = gispub_path or check_node_gispublisher()
        if not gispub_path:
            # QProcess with no program crashes the whole QGIS process natively
            raise RuntimeError("The GISPublisher command was not found. Install it from the plugin's status bar.")

        self.generate = generate
        self._start_time = time.time()
        self.statusChanged.emit("Preparing layers...")
        QApplication.processEvents()

        self._emit_step("export", "running")
        self.copy_layers_directly()
        if self.cancelled:
            self._report_cancelled()
            return
        self._write_project_manifest()
        self._emit_step("export", "done")

        self._emit_step("stage", "running")
        self.copy_chart_folder()
        if self.cancelled:
            self._report_cancelled()
            return
        self.copy_model_folder()
        if self.cancelled:
            self._report_cancelled()
            return
        self._emit_step("stage", "done")

        args = []
        if generate:
            shapefiles_folder = self.temp_dir
            args.append(shapefiles_folder)
            args.append("-g")
            working_dir = self.output_dir
            if config_path:
                # Passing a config here is what makes the App name/Version
                # fields actually reach the CLI on a generate run — without
                # it, gispublisher falls back to its own default config.json
                # ("test"/"2.0.0"). Its own --config resolution is
                # cwd-relative with no absolute-path support, so the config
                # must live in (and cwd must be) the same directory — which
                # build_deploy_config's dest_dir already arranges to be
                # output_dir, so this ends up unchanged in practice.
                config_path = pathlib.Path(config_path)
                args.append("--config")
                args.append(config_path.name)
                working_dir = str(config_path.parent)
        else:  # deploy (config_path is required — validated above)
            shapefiles_folder = self.temp_dir
            config_path = pathlib.Path(config_path)

            args.append(shapefiles_folder)
            args.append("--config")
            args.append(config_path.name)
            working_dir = str(config_path.parent)
            if update_data:
                args.append("--update-data")
        # Structured progress; a CLI that predates the flag ignores it and the UI
        # falls back to the plain log (see DeployProgress.cli_reported).
        args.extend(["--progress", "json"])
        self.run_gispublisher(gispub_path, args, working_dir)

    def _report_cancelled(self):
        """Used when Cancel is clicked during staging, before the gispublisher
        QProcess (whose own `finished` signal normally drives this) even exists."""
        self.exit_code = -1
        self.finishedRun.emit(-1, True)

    def run_gispublisher(self, gispub_path, args, working_dir=None):
        self.statusChanged.emit("Running GISPublisher...")

        for layer_name, ok, message in self.export_results:
            if not ok:
                self.log_lines.append(f"[EXPORT] {layer_name}: NOT PUBLISHED ({message})")
        for layer_name, ok, message in self.sld_results:
            if ok:
                self.log_lines.append(f"[STYLE] {layer_name}: style exported")
            else:
                suffix = f" ({message})" if message else ""
                self.log_lines.append(f"[STYLE] {layer_name}: style not exported{suffix}")
        # Everything collected while staging, shown before the CLI's own output
        for line in self.log_lines:
            self.logLine.emit(line)

        self.process = QProcess(self)
        self.process.setProgram(gispub_path)
        self.process.setArguments(args)
        if self.extra_env:
            environment = QProcessEnvironment.systemEnvironment()
            for name, value in self.extra_env.items():
                environment.insert(name, value)
            self.process.setProcessEnvironment(environment)

        if working_dir:
            self.process.setWorkingDirectory(working_dir)

        self.process.readyReadStandardOutput.connect(self.handle_stdout)
        self.process.readyReadStandardError.connect(self.handle_stderr)
        self.process.finished.connect(self.finished)
        self.process.errorOccurred.connect(self._on_process_error)

        self.process.start()

    def _on_process_error(self, error):
        # FailedToStart never reaches `finished`: without this a missing/broken
        # CLI would leave the run hanging forever.
        if error == QProcess.ProcessError.FailedToStart:
            self._add_log(f"[ERROR] Could not start GISPublisher: {self.process.errorString()}")
            self.exit_code = -1
            self.finishedRun.emit(-1, False)

    def cancel(self):
        """Stop the run: mark it cancelled (staging loops check the flag) and kill
        the CLI together with what it spawned (docker compose, ssh...)."""
        self.cancelled = True
        if self.process and self.process.state() != QProcess.ProcessState.NotRunning:
            _kill_process_tree(self.process.processId())
            self.process.kill()

    def _record_output(self, text):
        for line in text.splitlines():
            if line.strip():
                self.log_lines.append(line)
                match = _HOST_URL_RE.search(line)
                if match:
                    self.resulting_host = match.group(0).rstrip(".,;")

    def _handle_event(self, event):
        """A parsed `@@gp` event: forwarded as-is, plus a readable log line."""
        kind = event.get("event")
        if kind == "result" and event.get("url"):
            self.resulting_host = event["url"]
        if kind == "log":
            line = event.get("line", "")
            self.log_lines.append(line)
            self.logLine.emit(line)
            return
        if kind == "step":
            label = event.get("label") or event.get("id")
            status = event.get("status")
            if status == "running":
                self._add_log(f"> {label}...")
            elif status == "failed":
                self._add_log(f"[ERROR] {label} failed: {event.get('detail', '')}".rstrip())
            elif status == "skipped":
                self._add_log(f"> {label}: skipped {event.get('detail', '')}".rstrip())
        self.progressEvent.emit(event)

    def _handle_lines(self, lines, stderr=False):
        for line in lines:
            event = deploy_progress.parse_line(line)
            if event is not None:
                self._handle_event(event)
                continue
            if not line.strip():
                continue
            text = f"[ERROR] {line}" if stderr else line
            self._record_output(text)
            self.logLine.emit(text)

    def handle_stdout(self):
        # errors="replace": a non-UTF-8 byte from the CLI (e.g. a Windows console's
        # native codepage) must not raise inside this Qt slot and kill the run.
        text = bytes(self.process.readAllStandardOutput()).decode("utf-8", errors="replace")
        self._handle_lines(self._out_buffer.feed(text))

    def handle_stderr(self):
        text = bytes(self.process.readAllStandardError()).decode("utf-8", errors="replace")
        self._handle_lines(self._err_buffer.feed(text), stderr=True)

    def failed_export_layers(self):
        """Layers whose export_results entry recorded a failure — dropped rasters,
        rejected providers, and export errors alike. Checked when the run ends so
        a run where some layers didn't make it in is never reported as a bare,
        unqualified success.
        """
        return [(name, message) for name, ok, message in self.export_results if not ok]

    def duration_seconds(self):
        if self._start_time is None:
            return None
        return time.time() - self._start_time

    def finished(self, exitCode, exitStatus):
        # Output the process wrote without a trailing newline
        self._handle_lines(self._out_buffer.flush())
        self._handle_lines(self._err_buffer.flush(), stderr=True)
        self.exit_code = exitCode
        self.finishedRun.emit(exitCode, self.cancelled)


def _kill_process_tree(pid):
    """Best effort: terminate `pid`'s children (docker compose, ssh, scp...), which
    QProcess.kill() alone would leave running. The process itself is killed by the
    caller."""
    if not pid:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(  # nosec B603 B607 - fixed system tool, pid is an int
                ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
                capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            subprocess.run(  # nosec B603 B607 - fixed system tool, pid is an int
                ["pkill", "-KILL", "-P", str(int(pid))], capture_output=True, timeout=15,
            )
    except (OSError, subprocess.SubprocessError):
        pass
