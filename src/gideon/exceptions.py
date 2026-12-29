class AuthError(Exception):
    pass

class NoCreditsError(Exception):
    """OpenRouter answered 402. That doesn't always mean the balance is empty.

    retry_after: seconds to wait, when the rejection is only temporary
    too_expensive: this one request costs too much, a smaller one may pass
    """

    def __init__(self, message: str, retry_after: float | None = None, too_expensive: bool = False):
        super().__init__(message)
        self.retry_after = retry_after
        self.too_expensive = too_expensive

class NetworkError(Exception):
    pass

class PickerCancelled(Exception):
    pass