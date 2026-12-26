"""M12-1: Proof-Carrying Paper Studio & Adversarial Peer-Review Loop."""
from .ast_nodes import (
    PAPER_SCHEMA_VERSION,
    SECTION_KINDS,
    BoundCitation,
    BoundFigureSpec,
    BoundMechanismVerdict,
    BoundMetricValue,
    BoundTable,
    PaperDocument,
    PaperSection,
)
from .compiler import (
    PaperCompileResult,
    PaperIssue,
    PaperVerificationResult,
    ProofCarryingPaperCompiler,
    find_unbound_quantitative_claims,
    render_manuscript_md,
    render_manuscript_tex,
    validate_paper_document,
    verify_compiled_paper,
)
from .peer_review import (
    AdversarialPeerReviewer,
    FollowUpDesignRequest,
    PeerReviewReport,
    ReviewCritique,
)

__all__ = [
    "PAPER_SCHEMA_VERSION",
    "SECTION_KINDS",
    "AdversarialPeerReviewer",
    "BoundCitation",
    "BoundFigureSpec",
    "BoundMechanismVerdict",
    "BoundMetricValue",
    "BoundTable",
    "FollowUpDesignRequest",
    "PaperCompileResult",
    "PaperDocument",
    "PaperIssue",
    "PaperSection",
    "PaperVerificationResult",
    "PeerReviewReport",
    "ProofCarryingPaperCompiler",
    "ReviewCritique",
    "find_unbound_quantitative_claims",
    "render_manuscript_md",
    "render_manuscript_tex",
    "validate_paper_document",
    "verify_compiled_paper",
]
