class ServiceError(Exception):
    """业务规则错误。code 为建议的 HTTP 状态码。"""

    def __init__(self, message: str, code: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
