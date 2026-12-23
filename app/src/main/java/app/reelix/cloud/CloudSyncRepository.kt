package app.reelix.cloud

import app.reelix.core.Clock
import app.reelix.core.ReelixLog
import app.reelix.data.db.ReelixDatabase
import app.reelix.data.db.entity.ProcessingEventEntity
import app.reelix.data.db.entity.ProcessingResultEntity
import app.reelix.data.repository.SavedItemRepository
import app.reelix.data.repository.SearchIndexer
import app.reelix.data.repository.TagNormalizer
import app.reelix.data.settings.SettingsRepository
import app.reelix.domain.model.ProcessingStage
import app.reelix.domain.model.ProcessingStatus
import app.reelix.domain.model.StageStatus
import app.reelix.domain.model.TagSource
import androidx.room.withTransaction
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import java.io.File

class CloudSyncRepository(
    private val db: ReelixDatabase,
    private val savedItemRepository: SavedItemRepository,
    private val cloudClient: CloudSyncClient,
    private val settingsRepository: SettingsRepository,
    private val indexer: SearchIndexer,
    private val clock: Clock,
) {
    private val itemDao = db.savedItemDao()
    private val processingDao = db.processingDao()
    private val reprocessMutex = Mutex()
    private val uploadMutex = Mutex()
    private val syncMutex = Mutex()

    @Volatile
    var lastUploadError: String? = null
        private set

    fun consumeLastUploadError(): String? {
        val err = lastUploadError
        lastUploadError = null
        return err
    }

    suspend fun createOrGetVaultFolder(): Result<String> {
        val result = cloudClient.createOrGetVaultFolder()
        result.onSuccess { folderId ->
            if (folderId.isNotBlank() && settingsRepository.current().cloudDriveFolderId.isBlank()) {
                settingsRepository.update { it.copy(cloudDriveFolderId = folderId) }
            }
        }
        return result
    }

    suspend fun createCrossClientTestProbe(): Result<CrossClientProbeResult> = cloudClient.createCrossClientTestProbe()

    suspend fun verifyCrossClientTestProbe(fileId: String): Result<CrossClientProbeVerification> =
        cloudClient.verifyCrossClientTestProbe(fileId)

    suspend fun cleanupCrossClientTestProbe(folderId: String, fileId: String): Result<Boolean> =
        cloudClient.cleanupCrossClientTestProbe(folderId, fileId)

    /**
     * Triggers generation-based reprocessing from scratch for an existing Reelix item.
     *
     * Concurrency & Process Recreation Invariants:
     * 1. Single-process serialization: An in-memory [reprocessMutex] serializes concurrent coroutine
     *    invocations within the application process, preventing duplicate generation bumps.
     * 2. Process recreation idempotency: Across Android process recreation, device rotation, or app restarts,
     *    the remote Google Drive manifest status is checked first. If the remote manifest is already
     *    `QUEUED` or `PROCESSING` in an active generation, the request safely completes with success
     *    and reconciles Room state without incrementing the generation again.
     * 3. Server-enforced conditional write (TOCTOU protection): The submitted [newManifest] carries
     *    [remoteManifest.etag]. Google Drive and the client enforce `If-Match` conditional updates,
     *    rejecting stale writes with HTTP 412 if the remote manifest changed concurrently.
     * 4. Safe Room transactional alignment: Room is only mutated after Google Drive submission succeeds.
     */
    suspend fun reprocessItemFromScratch(itemId: String): Result<Boolean> = withContext(Dispatchers.IO) {
        reprocessMutex.withLock {
            if (!cloudClient.isConfigured()) {
                return@withLock Result.failure(IllegalStateException("Google Drive cloud client is not configured"))
            }
            val item = itemDao.getById(itemId)
                ?: return@withLock Result.failure(IllegalArgumentException("Item $itemId not found in local database"))

            val remoteManifest = cloudClient.fetchJobManifest(itemId)
                ?: return@withLock Result.failure(IllegalStateException("Authoritative manifest for $itemId not found on Google Drive"))

            // Idempotent guard: if already QUEUED or PROCESSING in active generation, do not duplicate
            if (remoteManifest.status == "QUEUED" || remoteManifest.status == "PROCESSING") {
                ReelixLog.d("Item $itemId is already ${remoteManifest.status} in generation ${remoteManifest.generation}; duplicate reprocess ignored")
                if (item.processingStatus != ProcessingStatus.QUEUED && item.processingStatus != ProcessingStatus.PROCESSING) {
                    val now = clock.now()
                    db.withTransaction {
                        processingDao.deleteResultsFor(itemId)
                        processingDao.resetJobs(itemId, ProcessingStage.entries, now)
                        itemDao.updateProcessingStatus(
                            id = itemId,
                            status = ProcessingStatus.QUEUED,
                            nextAttemptAt = null,
                            lastError = null,
                            now = now,
                        )
                        itemDao.setAudioExtractionStatus(itemId, StageStatus.PENDING, now)
                        itemDao.setTranscriptionStatus(itemId, StageStatus.PENDING, now)
                        itemDao.setAnalysisStatus(itemId, StageStatus.PENDING, now)
                        indexer.reindex(itemId)
                    }
                }
                return@withLock Result.success(true)
            }

            val currentGen = remoteManifest.generation
            val nextGen = currentGen + 1
            val now = clock.now()

            // Archive current generation snapshot into historicalGenerations
            val historicalList = remoteManifest.historicalGenerations.toMutableList()
            historicalList.add(remoteManifest.toJson())

            val userTags = db.tagDao().tagsForItem(itemId).map { it.name }

            val newManifest = CloudJobManifest(
                schemaVersion = 1,
                recordRevision = remoteManifest.recordRevision + 1L,
                version = 1,
                generation = nextGen,
                historicalGenerations = historicalList,
                itemId = itemId,
                source = item.source.name,
                originalUrl = item.originalUrl,
                caption = item.caption ?: item.userCaption,
                userNotes = item.userNotes,
                category = item.category,
                userTags = userTags,
                status = "QUEUED",
                claimedBy = null,
                claimedAt = null,
                leaseTimeoutMs = 900_000L,
                etag = remoteManifest.etag,
                createdAt = item.createdAt,
                updatedAt = now,
                retryCount = 0,
                maxRetries = 3,
                nextRetryAt = null,
                errorMessage = null,
                media = null, // Ensure fresh acquisition from scratch
                stages = CloudStageStates(
                    acquisition = if (!item.originalUrl.isNullOrBlank()) "PENDING" else "SKIPPED",
                    audioExtraction = "PENDING",
                    transcription = "PENDING",
                    ocr = "PENDING",
                    geminiAnalysis = "PENDING",
                ),
                results = CloudJobResults(),
            )

            val submitted = cloudClient.submitJobManifest(newManifest)
            if (!submitted) {
                return@withLock Result.failure(IllegalStateException("Failed to submit generation $nextGen manifest to Google Drive"))
            }

            // Only mutate Room AFTER Google Drive submission succeeds
            db.withTransaction {
                processingDao.deleteResultsFor(itemId)
                processingDao.resetJobs(itemId, ProcessingStage.entries, now)

                itemDao.updateProcessingStatus(
                    id = itemId,
                    status = ProcessingStatus.QUEUED,
                    nextAttemptAt = null,
                    lastError = null,
                    now = now,
                )
                itemDao.setAudioExtractionStatus(itemId, StageStatus.PENDING, now)
                itemDao.setTranscriptionStatus(itemId, StageStatus.PENDING, now)
                itemDao.setAnalysisStatus(itemId, StageStatus.PENDING, now)

                processingDao.insertEvent(
                    ProcessingEventEntity(
                        savedItemId = itemId,
                        stage = null,
                        status = "REPROCESS_GENERATION_STARTED",
                        message = "Reprocessing started for generation $nextGen from scratch",
                        createdAt = now,
                    ),
                )
                indexer.reindex(itemId)
            }

            Result.success(true)
        }
    }

    suspend fun uploadPendingItem(itemId: String): Boolean = withContext(Dispatchers.IO) {
        uploadMutex.withLock {
            uploadPendingItemLocked(itemId)
        }
    }

    private suspend fun uploadPendingItemLocked(itemId: String): Boolean {
        val item = itemDao.getById(itemId) ?: return false
        val previousStatus = item.processingStatus
        if (!cloudClient.isConfigured()) {
            val authErr = settingsRepository.lastDriveAuthError()
            if (!authErr.isNullOrBlank()) {
                lastUploadError = authErr
                if (previousStatus == ProcessingStatus.WAITING_UPLOAD) {
                    itemDao.updateProcessingStatus(
                        id = itemId,
                        status = ProcessingStatus.WAITING_UPLOAD,
                        nextAttemptAt = clock.now() + 300_000L,
                        lastError = authErr,
                        now = clock.now(),
                    )
                }
            }
            ReelixLog.w("Cloud client is not configured or Drive auth missing; skipping upload for $itemId")
            return false
        }

        // Canonical root folder persistence: if Settings doesn't have folder ID saved, ensure & persist it
        val currentFolder = settingsRepository.current().cloudDriveFolderId
        if (currentFolder.isBlank()) {
            val vaultRes = cloudClient.createOrGetVaultFolder()
            vaultRes.onSuccess { fid ->
                if (fid.isNotBlank()) {
                    settingsRepository.update { it.copy(cloudDriveFolderId = fid) }
                }
            }
        }

        val startNow = clock.now()
        // Mark UPLOADING only when transitioning from WAITING_UPLOAD/WAITING_RETRY so QUEUED items don't thrash
        if (previousStatus != ProcessingStatus.QUEUED) {
            itemDao.updateProcessingStatus(
                id = itemId,
                status = ProcessingStatus.UPLOADING,
                nextAttemptAt = null,
                lastError = null,
                now = startNow,
            )
        }

        val mediaFile = item.mediaPath?.let { File(it) }?.takeIf { it.exists() }
        var mediaInfo: CloudMediaInfo? = null

        if (mediaFile != null) {
            val mimeType = item.mediaMimeType ?: "video/mp4"
            val uploadRes = cloudClient.uploadMedia(
                file = mediaFile,
                mimeType = mimeType,
                originalFileName = item.mediaFileName ?: mediaFile.name,
                itemId = itemId,
            )
            when (uploadRes) {
                is CloudUploadResult.Success -> {
                    mediaInfo = CloudMediaInfo(
                        fileName = item.mediaFileName ?: mediaFile.name,
                        mimeType = mimeType,
                        driveFileId = uploadRes.driveFileId,
                        sizeBytes = uploadRes.sizeBytes,
                        durationMs = item.mediaDurationMs,
                    )
                }
                is CloudUploadResult.Failure -> {
                    val authErr = settingsRepository.lastDriveAuthError()
                    val reason = if (!authErr.isNullOrBlank()) authErr else "Media upload failed: ${uploadRes.error}"
                    lastUploadError = reason
                    ReelixLog.w("Failed to upload media for item $itemId: $reason")
                    itemDao.updateProcessingStatus(
                        id = itemId,
                        status = ProcessingStatus.WAITING_UPLOAD,
                        nextAttemptAt = startNow + 60_000L,
                        lastError = reason,
                        now = startNow,
                    )
                    processingDao.insertEvent(
                        ProcessingEventEntity(
                            savedItemId = itemId,
                            stage = ProcessingStage.ACQUISITION,
                            status = "UPLOAD_FAILED",
                            message = reason,
                            createdAt = startNow,
                        ),
                    )
                    return false
                }
            }
        }

        val userTags = db.tagDao().tagsForItem(itemId).map { it.name }
        val remoteManifest = cloudClient.fetchJobManifest(itemId)
        if (remoteManifest != null && remoteManifest.status == "COMPLETED") {
            ReelixLog.d("Item $itemId is already COMPLETED on Google Drive; skipping upload and preserving completion")
            lastUploadError = null
            return true
        }
        if (remoteManifest != null && remoteManifest.status == "QUEUED") {
            ReelixLog.d("Item $itemId is already confirmed QUEUED on Google Drive queue; avoiding redundant re-upload")
            val confirmedNow = clock.now()
            itemDao.updateProcessingStatus(
                id = itemId,
                status = ProcessingStatus.QUEUED,
                nextAttemptAt = null,
                lastError = null,
                now = confirmedNow,
            )
            lastUploadError = null
            return true
        }
        val manifest = if (remoteManifest != null && remoteManifest.status == "PROCESSING") {
            // Safe resubmit: preserve active status and stage results
            ReelixLog.d("Preserving remote ${remoteManifest.status} status for item $itemId during resubmission")
            remoteManifest.copy(
                caption = item.caption ?: item.userCaption,
                userNotes = item.userNotes,
                category = item.category,
                userTags = userTags,
                recordRevision = remoteManifest.recordRevision + 1,
                updatedAt = clock.now(),
            )
        } else {
            CloudJobManifest(
                schemaVersion = 1,
                recordRevision = (remoteManifest?.recordRevision ?: 0L) + 1L,
                itemId = itemId,
                source = item.source.name,
                originalUrl = item.originalUrl,
                caption = item.caption ?: item.userCaption,
                userNotes = item.userNotes,
                category = item.category,
                userTags = userTags,
                status = "QUEUED",
                createdAt = item.createdAt,
                updatedAt = clock.now(),
                media = mediaInfo ?: remoteManifest?.media,
                stages = CloudStageStates(
                    acquisition = if (mediaInfo != null || remoteManifest?.media != null) "SKIPPED" else "PENDING",
                    audioExtraction = "PENDING",
                    transcription = "PENDING",
                    ocr = "PENDING",
                    geminiAnalysis = "PENDING",
                ),
            )
        }

        val submitted = cloudClient.submitJobManifest(manifest)
        if (submitted) {
            val confirmedNow = clock.now()
            // Honest state: item is confirmed QUEUED on Google Drive queue (or PROCESSING if already processing remotely)
            val nextStatus = if (remoteManifest?.status == "PROCESSING") ProcessingStatus.PROCESSING else ProcessingStatus.QUEUED
            itemDao.updateProcessingStatus(
                id = itemId,
                status = nextStatus,
                nextAttemptAt = null,
                lastError = null,
                now = confirmedNow,
            )
            processingDao.insertEvent(
                ProcessingEventEntity(
                    savedItemId = itemId,
                    stage = null,
                    status = "CLOUD_OFFLOADED",
                    message = "Job manifest confirmed on Google Drive queue (status: ${manifest.status})",
                    createdAt = confirmedNow,
                ),
            )
            lastUploadError = null
            return true
        } else {
            // Manifest submission failed: restore WAITING_UPLOAD with error and backoff
            val failNow = clock.now()
            val authErr = settingsRepository.lastDriveAuthError()
            val errMsg = if (!authErr.isNullOrBlank()) authErr else "Failed to submit job manifest to Google Drive queue"
            lastUploadError = errMsg
            itemDao.updateProcessingStatus(
                id = itemId,
                status = ProcessingStatus.WAITING_UPLOAD,
                nextAttemptAt = failNow + 60_000L,
                lastError = errMsg,
                now = failNow,
            )
            processingDao.insertEvent(
                ProcessingEventEntity(
                    savedItemId = itemId,
                    stage = ProcessingStage.ACQUISITION,
                    status = "UPLOAD_FAILED",
                    message = errMsg,
                    createdAt = failNow,
                ),
            )
            return false
        }
    }

    suspend fun uploadPendingDueItems(limit: Int = 10): Int = withContext(Dispatchers.IO) {
        uploadMutex.withLock {
            if (!cloudClient.isConfigured()) {
                val authErr = settingsRepository.lastDriveAuthError()
                if (!authErr.isNullOrBlank()) {
                    lastUploadError = authErr
                }
                return@withLock 0
            }
            val now = clock.now()
            itemDao.resetInterrupted(now)
            val dueIds = itemDao.dueCloudUploadItemIds(now, limit)
            var uploaded = 0
            for (id in dueIds) {
                val item = itemDao.getById(id)
                if (item != null && (item.processingStatus == ProcessingStatus.WAITING_UPLOAD || item.processingStatus == ProcessingStatus.QUEUED)) {
                    if (uploadPendingItemLocked(id)) {
                        uploaded++
                    }
                }
            }
            uploaded
        }
    }

    suspend fun syncCompletedJobs(): Int = withContext(Dispatchers.IO) {
        syncMutex.withLock {
            if (!cloudClient.isConfigured()) return@withLock 0

        val rawCompleted = cloudClient.listCompletedJobs()
        val completed = deduplicateManifests(rawCompleted)
        var syncedCount = 0

        for (manifest in completed) {
            val wasSynced = db.withTransaction {
                val item = itemDao.getById(manifest.itemId)
                    ?: manifest.originalUrl?.let { url ->
                        itemDao.findByNormalizedUrl(url)
                            ?: app.reelix.core.url.InstagramUrlParser.parse(url)?.normalizedUrl?.let { itemDao.findByNormalizedUrl(it) }
                    }
                    ?: return@withTransaction false
                val targetItemId = item.id

                // 3-Dimensional Staleness Protection (Generation -> Attempt Epoch -> Projection Version)
                val isStaleGeneration = manifest.generation < item.lastSyncedGeneration
                val isStaleEpoch = manifest.generation == item.lastSyncedGeneration && manifest.activeAttemptEpoch < item.lastSyncedAttemptEpoch
                val isStaleVersion = manifest.generation == item.lastSyncedGeneration &&
                    manifest.activeAttemptEpoch == item.lastSyncedAttemptEpoch &&
                    manifest.projectionVersion < item.lastSyncedProjectionVersion

                if (isStaleGeneration || isStaleEpoch || isStaleVersion) {
                    return@withTransaction false
                }

                // Do not re-sync an already settled COMPLETED item at the same (or older) dimensions
                if (
                    manifest.status == "COMPLETED" &&
                    item.processingStatus == ProcessingStatus.COMPLETED &&
                    manifest.generation <= item.lastSyncedGeneration &&
                    manifest.activeAttemptEpoch <= item.lastSyncedAttemptEpoch &&
                    manifest.projectionVersion <= item.lastSyncedProjectionVersion &&
                    (item.analysisStatus == StageStatus.SUCCEEDED || manifest.stages.geminiAnalysis != "SUCCEEDED")
                ) {
                    return@withTransaction false
                }

                val now = clock.now()
                val existingResults = processingDao.resultsFor(targetItemId)

                // Clean up previous generation results when a freshly completed generation arrives
                val activeResults = if (item.processingStatus != ProcessingStatus.COMPLETED && existingResults.isNotEmpty()) {
                    processingDao.deleteResultsFor(targetItemId)
                    emptyList()
                } else {
                    existingResults
                }

                // 0. Cloud-acquired media synchronization (idempotent; preserves existing valid local device media)
                val hasValidLocalMedia = item.mediaPath?.let { File(it).exists() } == true
                if (!hasValidLocalMedia && manifest.media != null && manifest.stages.acquisition == "SUCCEEDED") {
                    if (!item.mediaAvailable || item.mediaFileName != manifest.media.fileName) {
                        itemDao.updateMediaDetails(
                            id = targetItemId,
                            available = true,
                            mediaPath = item.mediaPath,
                            mediaMimeType = manifest.media.mimeType.ifBlank { item.mediaMimeType ?: "video/mp4" },
                            mediaSizeBytes = manifest.media.sizeBytes.takeIf { it > 0 } ?: item.mediaSizeBytes,
                            mediaDurationMs = manifest.media.durationMs ?: item.mediaDurationMs,
                            mediaFileName = manifest.media.fileName.ifBlank { item.mediaFileName },
                            now = now,
                        )
                    }
                }

                // 1. Audio and Transcription (idempotent: avoid duplicate result inserts)
                val hasExistingTranscript = activeResults.any { it.stage == ProcessingStage.TRANSCRIPTION }
                if (!hasExistingTranscript && manifest.results.transcript != null) {
                    processingDao.insertResult(
                        ProcessingResultEntity(
                            savedItemId = targetItemId,
                            stage = ProcessingStage.TRANSCRIPTION,
                            transcript = manifest.results.transcript,
                            providerId = "github-actions-whisper",
                            modelName = manifest.results.transcriptModel ?: "base",
                            generatedAt = now,
                        ),
                    )
                    itemDao.setTranscriptionStatus(targetItemId, StageStatus.SUCCEEDED, now)
                } else if (manifest.results.transcript != null && item.transcriptionStatus != StageStatus.SUCCEEDED) {
                    itemDao.setTranscriptionStatus(targetItemId, StageStatus.SUCCEEDED, now)
                }

                if (manifest.stages.acquisition == "SUCCEEDED" || manifest.status == "COMPLETED") {
                    itemDao.setExtractionStatus(targetItemId, StageStatus.SUCCEEDED, now)
                } else if (manifest.stages.acquisition == "SKIPPED") {
                    itemDao.setExtractionStatus(targetItemId, StageStatus.SKIPPED, now)
                } else if (manifest.stages.acquisition == "FAILED") {
                    itemDao.setExtractionStatus(targetItemId, StageStatus.FAILED, now)
                }

                if (manifest.stages.audioExtraction == "SUCCEEDED") {
                    itemDao.setAudioExtractionStatus(targetItemId, StageStatus.SUCCEEDED, now)
                } else if (manifest.stages.audioExtraction == "SKIPPED") {
                    itemDao.setAudioExtractionStatus(targetItemId, StageStatus.SKIPPED, now)
                } else if (manifest.stages.audioExtraction == "FAILED") {
                    itemDao.setAudioExtractionStatus(targetItemId, StageStatus.FAILED, now)
                }

                if (manifest.results.transcript == null) {
                    when (manifest.stages.transcription) {
                        "SUCCEEDED" -> itemDao.setTranscriptionStatus(targetItemId, StageStatus.SUCCEEDED, now)
                        "SKIPPED" -> itemDao.setTranscriptionStatus(targetItemId, StageStatus.SKIPPED, now)
                        "FAILED" -> itemDao.setTranscriptionStatus(targetItemId, StageStatus.FAILED, now)
                    }
                }

                // 1b. On-screen Visual Text (OCR) Result (idempotent: avoid duplicate result inserts)
                val hasExistingOcr = activeResults.any { it.stage == ProcessingStage.VISUAL_ANALYSIS }
                if (!hasExistingOcr && !manifest.results.ocrText.isNullOrBlank()) {
                    processingDao.insertResult(
                        ProcessingResultEntity(
                            savedItemId = targetItemId,
                            stage = ProcessingStage.VISUAL_ANALYSIS,
                            transcript = manifest.results.ocrText,
                            providerId = "github-actions-ocr",
                            modelName = "tesseract",
                            generatedAt = now,
                        ),
                    )
                }

                // 2. Gemini Analysis (idempotent: avoid duplicate result inserts)
                val analysis = manifest.results.analysis
                val hasExistingAnalysis = activeResults.any { it.stage == ProcessingStage.ANALYSIS }
                if (!hasExistingAnalysis && analysis != null) {
                    processingDao.insertResult(
                        ProcessingResultEntity(
                            savedItemId = targetItemId,
                            stage = ProcessingStage.ANALYSIS,
                            summary = analysis.summary,
                            detailedSummary = analysis.detailedSummary,
                            mainTopic = analysis.mainTopic,
                            category = analysis.category,
                            keywords = analysis.keywords.joinToString(", ").ifBlank { null },
                            suggestedTags = analysis.tags.joinToString(",").ifBlank { null },
                            keyTakeaways = analysis.keyTakeaways.joinToString("\n").ifBlank { null },
                            importantConcepts = analysis.importantConcepts.joinToString("\n").ifBlank { null },
                            actionableSteps = analysis.actionableSteps.joinToString("\n").ifBlank { null },
                            providerId = "github-actions-gemini",
                            modelName = analysis.modelName,
                            generatedAt = analysis.generatedAt,
                        ),
                    )
                    itemDao.setAnalysisStatus(targetItemId, StageStatus.SUCCEEDED, now)

                    // Apply AI tags
                    val aiTags = TagNormalizer.normalizeAll(analysis.tags)
                    if (aiTags.isNotEmpty()) {
                        savedItemRepository.replaceTagsLocked(targetItemId, aiTags, TagSource.AI, now)
                    }
                } else if (analysis != null && item.analysisStatus != StageStatus.SUCCEEDED) {
                    itemDao.setAnalysisStatus(targetItemId, StageStatus.SUCCEEDED, now)
                } else if (manifest.stages.geminiAnalysis == "FAILED") {
                    itemDao.setAnalysisStatus(targetItemId, StageStatus.FAILED, now)
                } else if (manifest.stages.geminiAnalysis == "SKIPPED") {
                    itemDao.setAnalysisStatus(targetItemId, StageStatus.SKIPPED, now)
                } else if (manifest.stages.geminiAnalysis == "NOT_CONFIGURED") {
                    itemDao.setAnalysisStatus(targetItemId, StageStatus.NOT_CONFIGURED, now)
                }

                // 3. Honest state determination based on cloud outcome
                when (manifest.status) {
                    "COMPLETED" -> {
                        val hasAnalysis = analysis != null && (analysis.summary.isNotBlank() || analysis.keyTakeaways.isNotEmpty())
                        val expectedAudio = manifest.media != null && manifest.stages.audioExtraction != "SKIPPED"
                        val hasTranscript = manifest.results.transcript?.isNotBlank() == true
                        val aiSkippedOrNotConfigured = manifest.stages.geminiAnalysis in listOf("SKIPPED", "NOT_CONFIGURED", "UNAVAILABLE")

                        // Persist multi-media metadata when present
                        if (manifest.mediaItems.isNotEmpty() || manifest.postType != "REEL") {
                            val itemsJson = if (manifest.mediaItems.isNotEmpty()) {
                                org.json.JSONArray(manifest.mediaItems.map { it.toJson() }).toString()
                            } else null
                            itemDao.updateMultiMediaDetails(
                                id = targetItemId,
                                postType = manifest.postType,
                                itemCount = manifest.mediaItems.size.coerceAtLeast(1),
                                itemsJson = itemsJson,
                                now = now,
                            )
                        }

                        if ((hasAnalysis || aiSkippedOrNotConfigured) && (!expectedAudio || hasTranscript)) {
                            // Truly completed (fully processed with AI or processed without AI analysis)
                            itemDao.markCompleted(targetItemId, now)
                            itemDao.setExtractionStatus(targetItemId, StageStatus.SUCCEEDED, now)
                            indexer.reindex(targetItemId)
                            val message = if (hasAnalysis) {
                                "Synchronized complete transcripts & Gemini analysis from GitHub Actions cloud worker"
                            } else {
                                "Synchronized complete media processing without AI analysis from GitHub Actions cloud worker"
                            }
                            processingDao.insertEvent(
                                ProcessingEventEntity(
                                    savedItemId = targetItemId,
                                    stage = ProcessingStage.COMPLETION,
                                    status = "CLOUD_SYNCED",
                                    message = message,
                                    createdAt = now,
                                ),
                            )
                        } else {
                            // Incomplete or empty results
                            val reason = if (!hasAnalysis && !aiSkippedOrNotConfigured) {
                                "Missing or empty analysis from cloud worker"
                            } else {
                                "Missing transcript from cloud worker"
                            }
                            itemDao.updateProcessingStatus(
                                id = targetItemId,
                                status = ProcessingStatus.NEEDS_ATTENTION,
                                nextAttemptAt = null,
                                lastError = reason,
                                now = now,
                            )
                            indexer.reindex(targetItemId)
                            processingDao.insertEvent(
                                ProcessingEventEntity(
                                    savedItemId = targetItemId,
                                    stage = ProcessingStage.COMPLETION,
                                    status = "CLOUD_INCOMPLETE",
                                    message = "Cloud processing incomplete ($reason); attention required",
                                    createdAt = now,
                                ),
                            )
                        }
                    }
                    "PROCESSING" -> {
                        itemDao.updateProcessingStatus(
                            id = targetItemId,
                            status = ProcessingStatus.PROCESSING,
                            nextAttemptAt = null,
                            lastError = null,
                            now = now,
                        )
                        // Sync granular running stages for accurate UI reflection
                        if (manifest.stages.acquisition == "RUNNING") {
                            itemDao.setExtractionStatus(targetItemId, StageStatus.RUNNING, now)
                        }
                        if (manifest.stages.audioExtraction == "RUNNING") {
                            itemDao.setAudioExtractionStatus(targetItemId, StageStatus.RUNNING, now)
                        }
                        if (manifest.stages.transcription == "RUNNING") {
                            itemDao.setTranscriptionStatus(targetItemId, StageStatus.RUNNING, now)
                        }
                        if (manifest.stages.geminiAnalysis == "RUNNING") {
                            itemDao.setAnalysisStatus(targetItemId, StageStatus.RUNNING, now)
                        }
                        if (item.processingStatus != ProcessingStatus.PROCESSING) {
                            processingDao.insertEvent(
                                ProcessingEventEntity(
                                    savedItemId = targetItemId,
                                    stage = null,
                                    status = "CLOUD_PROCESSING",
                                    message = "Job claimed by cloud worker (${manifest.claimedBy ?: "active"}); processing in progress",
                                    createdAt = now,
                                ),
                            )
                        }
                    }
                    "QUEUED" -> {
                        val shouldUpdateToQueued = item.processingStatus != ProcessingStatus.QUEUED &&
                            (
                                manifest.generation > item.lastSyncedGeneration ||
                                    (item.processingStatus != ProcessingStatus.COMPLETED && item.processingStatus != ProcessingStatus.NEEDS_ATTENTION)
                                )
                        if (shouldUpdateToQueued) {
                            itemDao.updateProcessingStatus(
                                id = targetItemId,
                                status = ProcessingStatus.QUEUED,
                                nextAttemptAt = null,
                                lastError = null,
                                now = now,
                            )
                        }
                    }
                    "WAITING_RETRY" -> {
                        itemDao.updateProcessingStatus(
                            id = targetItemId,
                            status = ProcessingStatus.WAITING_RETRY,
                            nextAttemptAt = manifest.nextRetryAt ?: 0L,
                            lastError = manifest.errorMessage,
                            now = now,
                        )
                        indexer.reindex(targetItemId)
                        processingDao.insertEvent(
                            ProcessingEventEntity(
                                savedItemId = targetItemId,
                                stage = ProcessingStage.COMPLETION,
                                status = "CLOUD_WAITING_RETRY",
                                message = "Authoritative Drive manifest set to WAITING_RETRY; synced to local Room database",
                                createdAt = now,
                            ),
                        )
                    }
                    "PARTIAL" -> {
                        val errorMsg = manifest.errorMessage ?: "Partial cloud processing; some stages incomplete"
                        itemDao.updateProcessingStatus(
                            id = targetItemId,
                            status = ProcessingStatus.NEEDS_ATTENTION,
                            nextAttemptAt = null,
                            lastError = errorMsg,
                            now = now,
                        )
                        indexer.reindex(targetItemId)
                        processingDao.insertEvent(
                            ProcessingEventEntity(
                                savedItemId = targetItemId,
                                stage = ProcessingStage.COMPLETION,
                                status = "CLOUD_PARTIAL",
                                message = "Synchronized partial cloud results: $errorMsg",
                                createdAt = now,
                            ),
                        )
                    }
                    "FAILED" -> {
                        val errorMsg = manifest.errorMessage ?: "Cloud processing failed"
                        itemDao.updateProcessingStatus(
                            id = targetItemId,
                            status = ProcessingStatus.NEEDS_ATTENTION,
                            nextAttemptAt = null,
                            lastError = errorMsg,
                            now = now,
                        )
                        indexer.reindex(targetItemId)
                        processingDao.insertEvent(
                            ProcessingEventEntity(
                                savedItemId = targetItemId,
                                stage = ProcessingStage.COMPLETION,
                                status = "CLOUD_FAILED",
                                message = "Cloud processing failed: $errorMsg",
                                createdAt = now,
                            ),
                        )
                    }
                }
                syncStageJobs(
                    itemId = targetItemId,
                    manifest = manifest,
                    hasVisualOcr = !manifest.results.ocrText.isNullOrBlank(),
                    now = now,
                )
                itemDao.updateSyncDimensions(
                    id = targetItemId,
                    gen = maxOf(item.lastSyncedGeneration, manifest.generation),
                    epoch = if (manifest.generation > item.lastSyncedGeneration) manifest.activeAttemptEpoch else maxOf(item.lastSyncedAttemptEpoch, manifest.activeAttemptEpoch),
                    ver = maxOf(item.lastSyncedProjectionVersion, manifest.projectionVersion),
                    now = now,
                )
                true
            }
            if (wasSynced) {
                syncedCount++
            }
        }

        syncedCount
        }
    }

    private suspend fun syncStageJobs(
        itemId: String,
        manifest: CloudJobManifest,
        hasVisualOcr: Boolean,
        now: Long,
    ) {
        val jobsByStage = processingDao.jobsFor(itemId).associateBy { it.stage }
        suspend fun updateStage(stage: ProcessingStage, status: StageStatus, error: String? = null, msg: String? = null) {
            val attempts = jobsByStage[stage]?.attempts ?: 0
            processingDao.updateJob(
                itemId = itemId,
                stage = stage,
                status = status,
                attempts = attempts,
                nextRetryAt = null,
                lastError = error,
                message = msg ?: "Synced from cloud (${status.label})",
                now = now,
            )
        }

        val acqStatus = mapCloudStageStatus(manifest.stages.acquisition).let {
            if (it == StageStatus.PENDING && manifest.status == "COMPLETED") StageStatus.SUCCEEDED else it
        }
        updateStage(ProcessingStage.VALIDATION, acqStatus)
        updateStage(ProcessingStage.ACQUISITION, acqStatus)
        updateStage(ProcessingStage.METADATA, acqStatus)
        updateStage(ProcessingStage.MEDIA_VERIFICATION, acqStatus)

        updateStage(ProcessingStage.AUDIO_EXTRACTION, mapCloudStageStatus(manifest.stages.audioExtraction))

        val transcriptStatus = if (manifest.results.transcript != null) {
            StageStatus.SUCCEEDED
        } else {
            mapCloudStageStatus(manifest.stages.transcription)
        }
        updateStage(ProcessingStage.TRANSCRIPTION, transcriptStatus)

        val ocrStatus = if (hasVisualOcr) {
            StageStatus.SUCCEEDED
        } else {
            mapCloudStageStatus(manifest.stages.ocr)
        }
        updateStage(ProcessingStage.VISUAL_ANALYSIS, ocrStatus)

        val analysisStatus = if (manifest.results.analysis != null) {
            StageStatus.SUCCEEDED
        } else {
            mapCloudStageStatus(manifest.stages.geminiAnalysis)
        }
        updateStage(ProcessingStage.ANALYSIS, analysisStatus)

        when (manifest.status) {
            "COMPLETED" -> {
                updateStage(ProcessingStage.TAGGING, if (manifest.results.analysis != null) StageStatus.SUCCEEDED else StageStatus.SKIPPED)
                updateStage(ProcessingStage.INDEXING, StageStatus.SUCCEEDED)
                updateStage(ProcessingStage.COMPLETION, StageStatus.SUCCEEDED)
            }
            "PARTIAL", "FAILED" -> {
                updateStage(ProcessingStage.COMPLETION, StageStatus.FAILED, error = manifest.errorMessage)
            }
            "PROCESSING" -> {
                updateStage(ProcessingStage.COMPLETION, StageStatus.RUNNING)
            }
        }
    }

    private fun deduplicateManifests(manifests: List<CloudJobManifest>): List<CloudJobManifest> {
        val byItem = LinkedHashMap<String, CloudJobManifest>()
        for (candidate in manifests) {
            val existing = byItem[candidate.itemId]
            if (existing == null || isManifestHigherPriority(candidate, existing)) {
                byItem[candidate.itemId] = candidate
            }
        }
        return byItem.values.toList()
    }

    private fun isManifestHigherPriority(candidate: CloudJobManifest, existing: CloudJobManifest): Boolean {
        if (candidate.generation != existing.generation) return candidate.generation > existing.generation
        if (candidate.activeAttemptEpoch != existing.activeAttemptEpoch) return candidate.activeAttemptEpoch > existing.activeAttemptEpoch
        if (candidate.projectionVersion != existing.projectionVersion) return candidate.projectionVersion > existing.projectionVersion
        if (candidate.recordRevision != existing.recordRevision) return candidate.recordRevision > existing.recordRevision
        return statusPriority(candidate.status) > statusPriority(existing.status)
    }

    private fun statusPriority(status: String): Int = when (status) {
        "COMPLETED" -> 4
        "PARTIAL", "FAILED" -> 3
        "PROCESSING", "WAITING_RETRY" -> 2
        "QUEUED" -> 1
        else -> 0
    }

    private fun mapCloudStageStatus(cloudStatus: String): StageStatus = when (cloudStatus.uppercase()) {
        "SUCCEEDED", "DONE" -> StageStatus.SUCCEEDED
        "RUNNING" -> StageStatus.RUNNING
        "SKIPPED" -> StageStatus.SKIPPED
        "NOT_CONFIGURED" -> StageStatus.NOT_CONFIGURED
        "UNAVAILABLE" -> StageStatus.UNAVAILABLE
        "FAILED" -> StageStatus.FAILED
        else -> StageStatus.PENDING
    }
}
