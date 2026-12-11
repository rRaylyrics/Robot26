"""Choice labels and confidence policy for local Jev judgments."""

OPTIONS = {
    "A": ("complete", "The final views clearly satisfy the completion condition."),
    "B": ("running", "Work is visibly in progress and the condition is not yet met."),
    "C": ("failed", "The final views clearly show a failed attempt or incorrect outcome."),
}
DEFAULT_THRESHOLD = 0.5


def probability_threshold(value):
    threshold = float(value)
    if not 0 <= threshold <= 1:
        raise ValueError("Jev probability threshold must be between 0 and 1.")
    return threshold


def select_status(probabilities, threshold):
    status = max(probabilities, key=probabilities.__getitem__)
    return status if probabilities[status] > threshold else "uncertain"
