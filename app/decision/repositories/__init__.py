"""Decision repositories, records and the protocols services depend on.

The definitions live in the modules of this package. Everything that used
to be importable from the single ``repositories`` module is re-exported
here, so ``from app.decision.repositories import ...`` keeps working.
"""

from app.decision.repositories.executor import (
    ClickHouseClient,
    PostgresExecutor,
    PsycopgPostgresExecutor,
)
from app.decision.repositories.records import (
    AdExperimentRecord,
    AdExperimentWrite,
    BookingIntentCohortRecord,
    ContentCandidateRecord,
    EvaluationFunnelRecord,
    GenerationRunRecord,
    MetricCountRecord,
    NextLoopGenerationAttemptRecord,
    NextLoopPreparationRecord,
    NextLoopPreparationStatusValue,
    NextLoopPreparationWrite,
    PromotionAnalysisRecord,
    PromotionEvaluationRecord,
    PromotionEvaluationWrite,
    PromotionRecord,
    PromotionRunRecord,
    PromotionRunWrite,
    PromotionTargetSegmentRecord,
    SegmentVectorRecord,
    UserBehaviorVectorRecord,
    UserSegmentAssignmentInsertRecord,
    UserSegmentAssignmentSourceRecord,
    UserSegmentAssignmentWrite,
)
from app.decision.repositories.protocols import (
    AdExperimentReader,
    AdExperimentWriter,
    ContentCandidateReader,
    EvaluationMetricReader,
    GenerationRunReader,
    NextLoopPreparationWriter,
    PromotionAnalysisReader,
    PromotionEvaluationWriter,
    PromotionReader,
    PromotionRunWriter,
    PromotionTargetSegmentReader,
    SegmentVectorReader,
    UserBehaviorVectorReader,
    UserSegmentAssignmentWriter,
)
from app.decision.repositories.promotion import (
    PromotionAnalysisRepository,
    PromotionRepository,
    PromotionTargetSegmentRepository,
)
from app.decision.repositories.generation import (
    ContentCandidateRepository,
    GenerationRunRepository,
)
from app.decision.repositories.run import (
    AdExperimentRepository,
    PromotionRunRepository,
)
from app.decision.repositories.assignment import (
    SegmentVectorRepository,
    UserBehaviorVectorRepository,
    UserSegmentAssignmentRepository,
)
from app.decision.repositories.evaluation import (
    EMAIL_CHANNEL,
    EvaluationMetricRepository,
    PromotionEvaluationRepository,
)
from app.decision.repositories.next_loop import (
    NextLoopPreparationConflictError,
    NextLoopPreparationRepository,
)

__all__ = [
    "AdExperimentReader",
    "AdExperimentRecord",
    "AdExperimentRepository",
    "AdExperimentWrite",
    "AdExperimentWriter",
    "BookingIntentCohortRecord",
    "ClickHouseClient",
    "ContentCandidateReader",
    "ContentCandidateRecord",
    "ContentCandidateRepository",
    "EMAIL_CHANNEL",
    "EvaluationFunnelRecord",
    "EvaluationMetricReader",
    "EvaluationMetricRepository",
    "GenerationRunReader",
    "GenerationRunRecord",
    "GenerationRunRepository",
    "MetricCountRecord",
    "NextLoopGenerationAttemptRecord",
    "NextLoopPreparationConflictError",
    "NextLoopPreparationRecord",
    "NextLoopPreparationRepository",
    "NextLoopPreparationStatusValue",
    "NextLoopPreparationWrite",
    "NextLoopPreparationWriter",
    "PostgresExecutor",
    "PromotionAnalysisReader",
    "PromotionAnalysisRecord",
    "PromotionAnalysisRepository",
    "PromotionEvaluationRecord",
    "PromotionEvaluationRepository",
    "PromotionEvaluationWrite",
    "PromotionEvaluationWriter",
    "PromotionReader",
    "PromotionRecord",
    "PromotionRepository",
    "PromotionRunRecord",
    "PromotionRunRepository",
    "PromotionRunWrite",
    "PromotionRunWriter",
    "PromotionTargetSegmentReader",
    "PromotionTargetSegmentRecord",
    "PromotionTargetSegmentRepository",
    "PsycopgPostgresExecutor",
    "SegmentVectorReader",
    "SegmentVectorRecord",
    "SegmentVectorRepository",
    "UserBehaviorVectorReader",
    "UserBehaviorVectorRecord",
    "UserBehaviorVectorRepository",
    "UserSegmentAssignmentInsertRecord",
    "UserSegmentAssignmentRepository",
    "UserSegmentAssignmentSourceRecord",
    "UserSegmentAssignmentWrite",
    "UserSegmentAssignmentWriter",
]
