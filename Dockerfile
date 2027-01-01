FROM python:3.12-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS base
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg rsgain libarchive-tools libchromaprint-tools flac && rm -rf /var/lib/apt/lists/*
COPY requirements-bootstrap.txt requirements.txt /tmp/
RUN python -m pip --disable-pip-version-check install --no-cache-dir --no-deps --only-binary=:all: \
        --require-hashes --force-reinstall -r /tmp/requirements-bootstrap.txt \
    && python -m pip --disable-pip-version-check install --no-cache-dir --only-binary=:all: \
        --require-hashes -r /tmp/requirements.txt \
    && python -m pip --disable-pip-version-check check \
    && python -m pip --disable-pip-version-check uninstall -y pip \
    && rm -r /usr/local/lib/python3.12/ensurepip \
    && rm /tmp/requirements-bootstrap.txt /tmp/requirements.txt
WORKDIR /app
ENV HOME=/tmp BEETSDIR=/tmp/beets PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY secret_store.py organize.py editions.py backups.py corrections.py resources_monitor.py audio_health.py health_ui.py duplicates.py storage.py discarded.py upload.py jelly_config.py playback.py personal.py init_state.py acoustic.py batch.py batch_audio.py catalog.py checks.py community.py comparison.py dependencies.py discovery.py jelly.py library_ui.py external_links.py lidarr.py maintenance.py mpscore.py pipeline.py preferences.py reuse.py server.py weekly_charts.py tags.py trash.py beets.yaml ./
COPY retag_delta.py flac_fast.py audio_signal.py gain_audit.py dlna.py dlna_audio.py upnp.py relay_core.py ./
COPY state_upgrade.py delivery.py delivery_ui.py queue_resume.py source_selection.py import_lossless.py delivery_profiles.py insights.py ./
COPY import_mapping.py import_review.py repair.py repair_apply.py repair_audio.py repair_sources.py repair_stage.py ./
COPY shared_session.py session_store.py session_catalog.py dlna_queue.py unified_catalog.py browser_remote.py ha_player.py service_api.py equalizer.py performance.py activity.py ollama_client.py ollama_compare.py playlist_bench.py playlist_ai.py playlist_dates.py playlist_mix.py ./
COPY jelly_link.py playlist_dynamic.py playlist_session.py batch_folders.py playlist_catalog.py playlist_audio.py playlist_engine.py playlist_profiles.py playlist_ui.py playlist_sync.py jellyfin_playlists.py ./
COPY bulk_import.py worker_client.py import_tasks.py audio_tasks.py audio_worker.py ./
COPY split_storage.py display_state.py bridge_agents.py bridge_qr.py bridge_release.py system_updates.py accounts.py auth_ui.py oidc_auth.py access_policy.py personal_access.py ./
COPY track_favorites.py listen_history.py listen_services.py listen_lyrics.py repair_complete.py shared_playlists.py music_radio.py discovery_backup.py ./
COPY operating_access.py module_policy.py integrations.py integration_capabilities.py plugin_packages.py plugin_worker.py extensions.py library_beta.py admin_beta.py sandbox_seed.py music_features.py library_editions.py library_migration.py migration_refs.py task_schedule.py backup_bundle.py isolated_restore.py recovery_cli.py ssd_protocol.py ./
COPY static/ ./static/
COPY mpscore.py /usr/local/lib/python3.12/site-packages/beetsplug/mpscore.py
USER 1000:1000
FROM base AS tests
COPY prototype/*.py ./prototype/
COPY tests/test_import_lossless.py ./
COPY relay/audio/engine.py relay/audio/__init__.py ./relay/audio/
COPY session_fixture.py bridge_pair.py relay_linux.py bridge_audio.py bridge_airplay.py bridge_volume.py native_display.py test_*.py ./
CMD ["sh", "-ec", "for f in test_*.py; do if [ \"$f\" != test_mb.py ]; then python \"$f\"; fi; done; python prototype/test_playlists.py; python -m unittest prototype.test_playlist_flow"]

FROM base AS runtime
ARG DEV_FIXTURES_ONLY=0
USER 0:0
RUN if [ "$DEV_FIXTURES_ONLY" = 1 ]; then touch /app/.fixtures-only; fi
USER 1000:1000
CMD ["python","server.py"]
