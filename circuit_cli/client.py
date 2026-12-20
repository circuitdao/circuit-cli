import asyncio
import json
import logging
import logging.config
import sys
import time
from math import floor, ceil

from typing import Any, Dict, Optional

import httpx
from httpx import AsyncClient
from chia.wallet.puzzles.p2_delegated_puzzle_or_hidden_puzzle import (
    puzzle_hash_for_synthetic_public_key,
)
from chia.wallet.trading.offer import Offer
from chia_rs import Coin, PrivateKey, SpendBundle
from circuit_cli.persistence import DictStore
from circuit_cli.utils import generate_ssks, sign_spends
from circuit_cli.verify_statutes import verify_statutes


log = logging.getLogger(__name__)


def truncate_list(val, max_items=3):
    """Truncate a list to a maximum number of items and append "..." if it exceeds the limit."""
    if isinstance(val, list) and len(val) > max_items:
        return f"[{', '.join(map(str, val[:max_items]))}... +{len(val) - max_items} more]"
    return val


def setup_console_logging():
    """Setup console-friendly logging for CLI usage.

    This function is safe to call multiple times and will NOT override
    an existing logging configuration (e.g., configured by the CLI based
    on --verbose). If no handlers are configured yet, it applies a sane
    default suitable for library usage.
    """
    root_logger = logging.getLogger()
    if root_logger.handlers:
        # Respect existing configuration set by the CLI.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("circuit_cli").setLevel(root_logger.level or logging.DEBUG)
        logging.getLogger("little_liquidator").setLevel(root_logger.level or logging.DEBUG)
        return

    # Fallback default (library context). Keep it simple and avoid duplicate handlers.
    handler = logging.StreamHandler(sys.stdout)
    formatter = logging.Formatter(fmt="%(levelname)s: %(message)s")
    handler.setFormatter(formatter)
    root_logger.addHandler(handler)
    root_logger.setLevel(logging.DEBUG)

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("circuit_cli").setLevel(logging.DEBUG)
    logging.getLogger("little_liquidator").setLevel(logging.DEBUG)


class APIError(Exception):
    """Custom exception for API-related errors."""

    def __init__(self, message: str, response: Optional[httpx.Response] = None, spend_bundle: str = None):
        super().__init__(message)
        self.response = response
        self.spend_bundle = spend_bundle


class CircuitRPCClient:
    """High-level asynchronous client for interacting with the Circuit RPC API.

    This client wraps HTTP requests to the Circuit API, handles spend bundle
    signing and submission, and provides convenience helpers for common
    workflows used by the CLI. It is designed for programmatic use as well as
    being driven by the circuit_cli entrypoints.

    Key features:
    - Manages a set of synthetic public/private keys derived from a master key.
    - Converts human-friendly amounts to on-chain units (mojos, MCAT, price units).
    - Standardizes payload construction and error handling.
    - Signs SpendBundles locally and submits them to the RPC service.
    - Optionally waits for transaction confirmation and can emit progress events.

    Notes:
    - Most methods correspond 1:1 with RPC endpoints and either fetch state
      or produce a SpendBundle to be signed and pushed.
    - Set "progress_handler" to a callable (sync or async) to receive progress
      updates during long-running operations like confirmations.
    - Use "set_fee_per_cost" to resolve dynamic fee presets (e.g. "fast").
    """

    def __init__(
        self,
        base_url: str,
        private_key: str,
        add_sig_data: str = None,
        fee_per_cost: int | str = "fast",
        client: Optional[AsyncClient] = None,
        key_count: int = 500,
        no_wait_for_tx: bool = False,
        dict_store_path: str = None,
        approval_mode: bool = False,
    ):
        """Create a CircuitRPCClient.

        Args:
            base_url: Base URL of the Circuit API service.
            private_key: Hex-encoded master private key for deriving synthetic keys.
            add_sig_data: Optional additional domain-separation string added to signatures.
            fee_per_cost: Either a numeric fee-per-cost value or a preset name (e.g. "fast", "medium").
            client: Optional pre-configured httpx.AsyncClient to use instead of creating a new one.
            key_count: Number of synthetic keys to derive from the master key.
            no_wait_for_tx: If True, skip waiting for confirmation after submitting transactions.
            approval_mode: If True, prompt user for confirmation before submitting any transaction.

        Notes:
            - If no private_key is provided, operations requiring signatures will fail.
            - Call set_fee_per_cost() before submitting transactions when using presets.
        """
        # Setup console-friendly logging
        setup_console_logging()

        if private_key:
            secret_key = PrivateKey.from_bytes(bytes.fromhex(private_key))
            synthetic_secret_keys = generate_ssks(secret_key, 0, key_count)
            synthetic_public_keys = [x.get_g1() for x in synthetic_secret_keys]
        else:
            log.warning(
                "** No master private key found. Set environment variable PRIVATE_KEY or use --private-key cmd line option. **"
            )
            synthetic_secret_keys = []
            synthetic_public_keys = []
        self.synthetic_secret_keys = synthetic_secret_keys
        self.synthetic_public_keys = synthetic_public_keys

        self.consts = {
            "price_PRECISION": 1000000,  # Default 6 decimals
            "MOJOS": 1000000000000,  # Default XCH to mojo conversion
            "MCAT": 1000,  # Default CAT decimals
        }
        self.base_url = base_url
        self.client = client if client is not None else httpx.AsyncClient(base_url=base_url, timeout=120)
        self.add_sig_data = add_sig_data
        self._fee_per_cost = fee_per_cost
        self.fee_per_cost: float | None = None
        self.no_wait_for_confirmation = no_wait_for_tx
        self.approval_mode = approval_mode
        self.store = DictStore(dict_store_path)
        # Optional progress handler for streaming progress events
        # It can be a sync or async callable accepting a single dict argument
        self.progress_handler = None
        # When True, print each HTTP endpoint used to stderr (human-friendly tracing)
        self.show_endpoints: bool = False
        # Cache for /statutes endpoint responses (key: full param, value: (response, timestamp))
        self._statutes_cache: Dict[bool, tuple[dict, float]] = {}

    async def _emit_progress(self, event: Dict[str, Any]):
        """Emit a progress event to the configured handler if set."""
        handler = self.progress_handler
        if handler is None:
            return
        try:
            if asyncio.iscoroutinefunction(handler):
                await handler(event)
            else:
                handler(event)
        except Exception as e:
            log.debug(f"Progress handler raised exception: {e}")

    async def _get_statutes_cached(self, full: bool = False) -> dict[str, Any]:
        """Get statutes with 1-minute caching to avoid bombarding the server.

        Args:
            full: If True, return the full set of statute definitions and metadata.

        Returns:
            Cached or fresh statutes response data.
        """
        current_time = time.time()
        cache_ttl = 60  # 1 minute cache

        # Check if we have a valid cached response
        if full in self._statutes_cache:
            cached_response, cached_time = self._statutes_cache[full]
            if current_time - cached_time < cache_ttl:
                log.debug(f"Using cached /statutes response (full={full}, age={current_time - cached_time:.1f}s)")
                return cached_response

        # No valid cache, make fresh request
        log.debug(f"Fetching fresh /statutes response (full={full})")
        response_data = await self._make_api_request("POST", "/statutes", {"full": full})

        # Store in cache
        self._statutes_cache[full] = (response_data, current_time)

        return response_data

    async def set_fee_per_cost(self) -> int:
        """Resolve and set fee_per_cost based on preset or explicit value.

        Returns:
            The resolved fee_per_cost value as an integer/float stored on self.fee_per_cost.
        """
        if self._fee_per_cost is None:
            self.fee_per_cost = 0.0
        elif self._fee_per_cost in ("fast", "medium"):
            try:
                response_data = await self._get_statutes_cached(full=False)
                fee_per_costs = response_data.get("fee_per_costs") if isinstance(response_data, dict) else None
                fee = fee_per_costs.get(self._fee_per_cost) if isinstance(fee_per_costs, dict) else None
                if fee is None:
                    raise ValueError(f"'{self._fee_per_cost}' missing from statutes fee_per_costs")
                self.fee_per_cost = float(fee)
            except (APIError, AttributeError, ValueError, TypeError) as err:
                log.warning(
                    "Failed to resolve fee_per_cost=%s from statutes endpoint (%s: %s). Falling back to 0.5",
                    self._fee_per_cost, type(err).__name__, err,
                )
                self.fee_per_cost = 0.5
        else:
            self.fee_per_cost = float(self._fee_per_cost)
        log.info("Set fee_per_cost to: %s", self.fee_per_cost)

    @property
    def synthetic_pks_hex(self) -> list[str]:
        """Get synthetic public keys as hex strings - commonly used in API calls."""
        return [key.to_bytes().hex() for key in self.synthetic_public_keys]

    async def _make_api_request(
        self,
        method: str,
        endpoint: str,
        json_data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> dict[str, Any] | list:
        """Make a standardized API request with error handling.

        Args:
            method: HTTP method (e.g., "GET", "POST").
            endpoint: API endpoint path, starting with "/".
            json_data: Optional JSON body for POST requests.
            params: Optional query parameters for GET requests.

        Returns:
            Parsed JSON response as a dict or list.

        Raises:
            APIError: If the request fails or a network error occurs.
            ValueError: If an unsupported HTTP method is used.
        """
        max_retries = 5
        retry_delay = 60.0  # Wait 60 seconds to allow rate limit window to reset (20 req/min)

        for attempt in range(max_retries):
            try:
                # Truncate lists in params and json_data for logging
                log_params = {k: truncate_list(v) for k, v in (params or {}).items()}
                log_json = {k: truncate_list(v) for k, v in (json_data or {}).items()}

                # Emit progress event for RPC request
                await self._emit_progress(
                    {
                        "event": "rpc_request",
                        "method": method.upper(),
                        "endpoint": endpoint,
                        "message": f"Making {method.upper()} request to {endpoint}",
                    }
                )

                log.info(f"Making request to {method} {endpoint} with params {log_params} and json_data {log_json}")
                # Optional human-friendly endpoint trace in text mode
                if getattr(self, "show_endpoints", False):
                    try:
                        import sys as _sys

                        base = getattr(self, "base_url", "")
                        _sys.stderr.write(f"→ HTTP {method.upper()} {base}{endpoint}\n")
                        _sys.stderr.flush()
                    except Exception:
                        pass
                if method.upper() == "GET":
                    response = await self.client.get(endpoint, params=params)
                elif method.upper() == "POST":
                    response = await self.client.post(endpoint, json=json_data)
                else:
                    raise ValueError(f"Unsupported HTTP method: {method}")

                if response.is_error:
                    # Check for 429 rate limit error
                    if response.status_code == 429:
                        if attempt < max_retries - 1:
                            # Wait for rate limit window to reset (60s for 20 req/min limit)
                            log.warning(
                                f"Rate limit exceeded (429) for {method} {endpoint}. "
                                f"Retrying in {retry_delay:.1f} seconds (attempt {attempt + 1}/{max_retries})..."
                            )
                            await asyncio.sleep(retry_delay)
                            continue  # Retry the request
                        else:
                            # Max retries reached
                            error_msg = f"API request failed after {max_retries} retries due to rate limiting: {method} {endpoint}"
                            try:
                                error_detail = response.json().get("detail", str(response.content))
                                error_msg += f" - {error_detail}"
                            except Exception:
                                error_msg += f" - Status: {response.status_code}, Content: {response.content}"
                            log.error(error_msg)
                            raise APIError(error_msg, response)

                    # Handle other errors immediately
                    error_msg = f"API request failed: {method} {endpoint}"
                    try:
                        error_detail = response.json().get("detail", str(response.content))
                        error_msg += f" - {error_detail}"
                    except Exception:
                        error_msg += f" - Status: {response.status_code}, Content: {response.content}"

                    log.error(error_msg)
                    raise APIError(error_msg, response)

                return response.json()

            except httpx.RequestError as e:
                error_msg = f"Network error during {method} {endpoint}: {e}"
                log.exception(error_msg)
                raise APIError(error_msg)
            except Exception as e:
                if isinstance(e, APIError):
                    raise
                error_msg = f"Unexpected error during {method} {endpoint}: {e}"
                log.exception(error_msg)
                raise APIError(error_msg)

        # This should never be reached due to the raise in the loop, but for completeness:
        error_msg = f"API request failed: {method} {endpoint} - Max retries exceeded"
        raise APIError(error_msg)

    @staticmethod
    def _expect_list(data: Any, endpoint: str = "") -> list:
        """Validate that a list-returning endpoint actually returned a JSON list of objects.

        A well-behaved backend either returns a list here or an error status (which
        _make_api_request turns into a raised APIError). But an edge/proxy in front of
        the API can return a 2xx with a non-list body (e.g. an error object during a
        backend restart), which would otherwise crash callers that iterate the result.
        Reject any non-list-of-dicts shape with a clear APIError so the caller's error
        handling runs instead.
        """
        if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
            raise APIError(
                f"Expected a list of objects from {endpoint or 'the API'}, got {type(data).__name__}"
            )
        return data

    def _build_base_payload(self, **kwargs) -> Dict[str, Any]:
        """Build base payload with synthetic_pks and other common fields."""
        payload = {
            "synthetic_pks": self.synthetic_pks_hex,
        }
        payload.update(kwargs)
        return payload

    def _build_transaction_payload(self, endpoint_specific_data: Dict[str, Any]) -> Dict[str, Any]:
        """Build payload for transaction endpoints.

        The resulting payload includes synthetic public keys and the resolved
        fee_per_cost value, merged with endpoint-specific fields provided.
        """
        base_payload = {
            "synthetic_pks": self.synthetic_pks_hex,
            "fee_per_cost": self.fee_per_cost,
        }
        base_payload.update(endpoint_specific_data)
        return base_payload

    def _convert_number(self, number: str | float | int | None, unit_type: str = None, round_up=False) -> int | None:
        """Convert a human-friendly number to on-chain units (if not already in on-chain units).

        Args:
            number: A str or float in human-friendly units, an int in on-chain units, or None.
            unit_type: Unit type to convert to. One of: "MOJOS", "MCAT", "PRICE".
            round_up: By default, converted numbers are rounded down, if ceil is True, converted number is rounded up.

        Returns:
            Integer number of base units according to the selected unit_type.

        Raises:
            ValueError: If an unknown unit_type is provided.
            TypeError: If number is of type other than str, float, int or None
        """
        if number is None:
            return None
        if isinstance(number, (str, float)):
            if unit_type == "MOJOS":
                if round_up:
                    return ceil(number * self.consts["MOJOS"])
                else:
                    return floor(number * self.consts["MOJOS"])
            elif unit_type == "MCAT":
                if round_up:
                    return ceil(number * self.consts["MCAT"])
                else:
                    return floor(number * self.consts["MCAT"])
            elif unit_type == "PRICE":
                if round_up:
                    return ceil(number * self.consts["price_PRECISION"])
                else:
                    return floor(number * self.consts["price_PRECISION"])
            elif unit_type is None:
                raise ValueError("Unit type must not be None when converting str or float to int")
            else:
                raise ValueError(f"Unknown unit type: {unit_type}")
        if isinstance(number, int):
            return number
        raise TypeError(f"Can only convert from str, float and int to int, got {type(number).__name__}")

    def _convert_statute_index(self, index: int | str | None, statute_indices: list[tuple[str, int]]) -> int | None:
        """Convert a Statute index given as an integer or substring of Statute name to an integer."""
        if index is None:
            return None
        elif index.isdigit() or index == "-1":
            index = int(index)
            if not index >= -1 and index <= 43:
                raise ValueError("Invalid Statute index. Must be an integer between -1 and 43 included")
            if index >= 0:
                print(f"Selected Statute: [{index}] {[name for name, idx in statute_indices if idx == index][0]}")
            else:
                print(f"Selected Statute: [{index}] Custom conditions announcement")
            return index
        elif isinstance(index, str):
            statute_names = [name for name, _ in statute_indices]
            matches = [sn for sn in statute_names if index.replace("_", " ").lower() in sn.replace("_", " ").lower()]
            if not matches:
                raise ValueError(f"Failed to match {index} to a Statute name")
            if len(matches) > 1:
                raise ValueError(
                    f"Failed to unambiguously match {index} to a Statute name. Matches: {', '.join(matches)}"
                )
            print(f"Selected Statute: [{[idx for name, idx in statute_indices if name == matches[0]][0]}] {matches[0]}")
            index = [idx for name, idx in statute_indices if name == matches[0]][0]
            return index
        else:
            raise ValueError(f"Statute index has invalid format")

    async def _process_transaction(
        self, endpoint: str, payload: Dict[str, Any], error_handling_info: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Process a transaction: make API call, sign bundle, push, and wait for confirmation.

        Args:
            endpoint: API endpoint
            payload: Request payload
            error_handling_info: Optional error handling information

        Returns:
            Response from sign_and_push
        """
        log.info("Processing transaction: %s%s", self.base_url, endpoint)
        # Make API request to get bundle
        response_data = await self._make_api_request("POST", endpoint, payload)

        # Extract bundle from response
        bundle_data = response_data.get("bundle")
        bundle = None
        if bundle_data:
            bundle = SpendBundle.from_json_dict(bundle_data)
        elif response_data.get("coin_spends"):
            bundle = SpendBundle.from_json_dict(response_data)
        if not bundle:
            raise APIError(f"No bundle in response from {endpoint}")
        log.info("Bundle extracted from response: %s", bundle.name().hex())
        # Sign and push transaction
        sig_response = await self.sign_and_push(bundle, error_handling_info)

        # Wait for confirmation
        signed_bundle = SpendBundle.from_json_dict(sig_response["bundle"])
        log.info("Waiting for confirmation of transaction ID %s", signed_bundle.name().hex())
        await self.wait_for_confirmation(signed_bundle)

        return sig_response

    async def _get_coin_name_if_needed(
        self, coin_name: Optional[str], endpoint: str, error_message: str = None, payload_extras=None
    ) -> str:
        """
        Helper method to get coin_name if not provided by querying the endpoint.

        Args:
            coin_name: The coin name if already provided
            endpoint: API endpoint to query for coin names
            error_message: Custom error message base (optional)

        Returns:
            The coin name to use
        """
        if coin_name:
            return coin_name

        # Query the endpoint to get available coins
        payload = self._build_base_payload()
        if payload_extras is not None:
            payload.update(payload_extras)
        data = await self._make_api_request("POST", endpoint, payload)
        base_error = error_message or "No coin found"
        assert len(data) > 0, base_error
        assert len(data) == 1, "More than one coin found. Must provide coin_name"
        return data[0]["name"]

    async def wait_for_confirmation(self, bundle: SpendBundle = None, blocks=None, stream: bool = False):
        """Wait until a transaction is confirmed or a number of blocks elapse.

        Args:
            bundle: Optional SpendBundle. If provided, waits for this transaction ID.
            blocks: Optional block count to wait for; if None, uses server defaults.
            stream: If True, yields progress events via progress_handler while waiting.

        Returns:
            A dict with receipt information if available or final status booleans.

        Notes:
            - When stream=True and bundle is provided, this becomes an async generator
              that yields progress events dicts until completion.
            - Otherwise, it returns True when done (backward compatible behavior).
        """
        if self.no_wait_for_confirmation:
            log.info("Skipping confirmation wait because no_wait_for_confirmation is set")
            if stream:
                # stream a single completion event for consistency
                async def _gen():
                    ev = {"event": "skipped", "reason": "no_wait_for_confirmation", "done": True}
                    await self._emit_progress(ev)
                    yield ev

                return _gen()
            else:
                await self._emit_progress({"event": "skipped", "reason": "no_wait_for_confirmation", "done": True})
                return True
        if bundle is not None and isinstance(bundle, SpendBundle):
            tx_id = bundle.name().hex()

            async def _wait_gen():
                attempt = 0
                while True:
                    attempt += 1
                    if getattr(self, "show_endpoints", False):
                        try:
                            import sys as _sys

                            base = getattr(self, "base_url", "")
                            _sys.stderr.write(f"→ HTTP POST {base}/transactions/status\n")
                            _sys.stderr.flush()
                        except Exception:
                            pass
                    response = await self.client.post("/transactions/status", json={"bundle": bundle.to_json_dict()})
                    if response.status_code != 200:
                        content = None
                        try:
                            content = response.json()
                        except Exception:
                            content = response.text
                        # Yield an error event and raise to stop
                        ev = {
                            "event": "error",
                            "attempt": attempt,
                            "status_code": response.status_code,
                            "content": content,
                            "tx_id": tx_id,
                        }
                        await self._emit_progress(ev)
                        yield ev
                        response.raise_for_status()
                    data = response.json()
                    status = data.get("status")
                    log.debug("Tx Status: %s", status)
                    # Include any extra fields to help the UI
                    ev = {"event": "poll", "attempt": attempt, "status": status, "tx_id": tx_id}
                    await self._emit_progress(ev)
                    yield ev
                    if status == "confirmed":
                        log.info("Transaction confirmed. ID %s", tx_id)
                        evc = {"event": "confirmed", "tx_id": tx_id, "done": True}
                        await self._emit_progress(evc)
                        yield evc
                        return
                    elif status == "failed":
                        evf = {"event": "failed", "tx_id": tx_id, "done": True}
                        await self._emit_progress(evf)
                        yield evf
                        raise ValueError(f"Transaction failed. ID {tx_id}")
                    log.info(f"Still waiting for confirmation of transaction ID {tx_id}")
                    await asyncio.sleep(20)

            if stream:
                return _wait_gen()
            else:
                # consume generator until it completes, returning boolean
                async for ev in _wait_gen():
                    if ev.get("event") in ("confirmed", "failed"):
                        # confirmed already returns before, failed raises; this is for completeness
                        pass
                return True
        elif blocks is not None:
            if stream:

                async def _blocks_gen():
                    # simulate block waiting progress events
                    total = int(blocks)
                    for i in range(total):
                        evs = {"event": "sleep", "remaining_blocks": total - i, "tx_id": None}
                        await self._emit_progress(evs)
                        yield evs
                        await asyncio.sleep(55)
                    evd = {"event": "done", "done": True}
                    await self._emit_progress(evd)
                    yield evd

                return _blocks_gen()
            else:
                # Emit a single done event after sleeping for compatibility
                await asyncio.sleep(blocks * 55)
                await self._emit_progress({"event": "done", "done": True})
                return True
        else:
            raise ValueError("Either bundle or number of blocks must be provided")

    async def sign_bundle(self, bundle: SpendBundle, error_handling_info: Optional[Dict[str, Any]] = None):
        """Sign a SpendBundle locally."""
        signed_bundle = await sign_spends(bundle.coin_spends, self.synthetic_secret_keys, add_data=self.add_sig_data)
        return signed_bundle

    async def sign_and_push(
        self, bundle: SpendBundle, error_handling_info: dict = None, sign=True, tx_type: str = None
    ):
        """Sign a SpendBundle locally and push it to the RPC service.

        Args:
            bundle: The unsigned or partially signed SpendBundle to sign.
            error_handling_info: Optional dict with server-specific error handling hints.
            tx_type: Optional description of transaction type for progress events.

        Returns:
            The server response JSON as a dict, typically including the signed bundle.

        Raises:
            APIError: If the push fails (non-2xx response).
        """
        if sign:
            signed_bundle = await sign_spends(
                bundle.coin_spends,
                self.synthetic_secret_keys,
                add_data=self.add_sig_data,
            )
        else:
            signed_bundle = bundle
        assert isinstance(signed_bundle, SpendBundle)

        # User approval check if approval mode is enabled
        if self.approval_mode:
            tx_id = signed_bundle.name().hex()
            tx_description = f"{'signed ' if sign else ''}transaction{f' ({tx_type})' if tx_type else ''}"

            print(f"\n⚠️  Transaction Approval Required")
            print(f"Transaction ID: {tx_id}")
            print(f"Type: {tx_description}")
            print(f"Base URL: {self.base_url}")

            try:
                # Use input() for synchronous user input
                response = input("Do you want to proceed with this transaction? (y/N): ").strip().lower()
                if response not in ["y", "yes"]:
                    print("❌ Transaction cancelled by user.")
                    raise APIError("Transaction cancelled by user approval")
                print("✅ Transaction approved by user.")
            except (KeyboardInterrupt, EOFError):
                print("\n❌ Transaction cancelled by user.")
                raise APIError("Transaction cancelled by user approval")

        # Emit progress event for transaction push
        tx_id = signed_bundle.name().hex()
        push_event = {
            "event": "transaction_push",
            "tx_id": tx_id,
            "message": f"Pushing {'signed ' if sign else ''}transaction{f' ({tx_type})' if tx_type else ''}",
        }
        if tx_type:
            push_event["transaction_type"] = tx_type
        await self._emit_progress(push_event)

        log.info("Signed bundle: %s, pushing", tx_id)
        response = await self.client.post(
            "/sign_and_push",
            json={
                "bundle_dict": signed_bundle.to_json_dict(),
                "signature": signed_bundle.aggregated_signature.to_bytes().hex(),
                "error_handling_info": error_handling_info,
            },
        )
        if response.is_error:
            error_msg = f"Error during transaction push: {response.content}"
            if error_handling_info is not None:
                error_msg += f" Error handling info: {error_handling_info}"
            raise APIError(error_msg, response, json.dumps(signed_bundle.to_json_dict()))
        log.info("Transaction signed and broadcast. ID %s", tx_id)
        return response.json()

    ### WALLET ###
    async def wallet_addresses(self, derivation_index: int, puzzle_hashes=False):
        payload = self._build_base_payload(
            derivation_index=derivation_index,
            include_puzzle_hashes=puzzle_hashes,
        )
        return await self._make_api_request("POST", "/wallet/addresses", payload)

    async def wallet_balances(self, ignore_coin_names: list[str] = None):
        """
        Get wallet balances for XCH, BYC, and CRT coins.

        Retrieves the current balance information for all supported coin types
        in the user's wallet. This includes XCH (Chia), BYC (stablecoin), and
        CRT (governance tokens) that are not currently in governance mode.

        Returns:
            dict: A dictionary containing balance information with keys:
                - xch_balance: XCH balance in mojos
                - byc_balance: BYC balance in mBYC
                - crt_balance: CRT balance in mCRT
                - total_coins: Total number of coins
                - pending_balance: Pending transactions balance

        Example:
            balances = client.wallet_balances()
            # Returns: {"xch_balance": 5000000000000, "byc_balance": 1500000, ...}
        """
        payload = self._build_base_payload(ignore_coin_names=ignore_coin_names)
        return await self._make_api_request("POST", "/balances", payload)

    async def wallet_coins(self, type=None, ignore_coin_names: list[str] = None):
        """
        Get detailed information about individual coins in the wallet.

        Retrieves information about individual coins owned by the wallet.
        By default, returns CRT coins not in governance mode, but can be
        filtered to show specific coin types.

        Args:
            type (str, optional): Filter coins by type. Options are:
                - "xch": XCH coins only
                - "byc": BYC coins only
                - "crt": CRT coins only
                - "all": All coin types
                - "gov": Governance coins only
                - "empty": Empty governance coins
                - "bill": Governance coins with bills
                - None: Default CRT coins not in governance mode

        Returns:
            dict: Contains coin information with keys:
                - coins: List of coin objects with details like coin_name, amount, etc.
                - total_count: Total number of coins
                - confirmed_count: Number of confirmed coins

        Example:
            coins_info = client.wallet_coins(type="xch")
            # Returns: {"coins": [...], "total_count": 5, "confirmed_count": 4}
            :param ignore_coin_names:
        """
        payload = self._build_base_payload(coin_type=type, ignore_coin_names=ignore_coin_names)
        response = self._expect_list(await self._make_api_request("POST", "/coins", payload), "/coins")
        for coin in response:
            if "symbol" in coin and "amount" in coin:
                coin[f"{coin['symbol'].lower()}_amount"] = coin.pop("amount")
        return response

    async def wallet_toggle(self, coin_name: str, info=False):
        """
        Convert a CRT coin between plain mode and governance mode.

        Toggles a CRT coin between plain CRT mode and governance mode.
        If the coin is in governance mode, exits to plain CRT. If the coin
        is plain CRT, activates governance mode.

        Args:
            coin_name (str): The name/ID of the coin to toggle
            info (bool): If True, show information about toggling without executing.
                        Defaults to False.

        Returns:
            dict: Transaction result or information about the toggle operation

        Example:
            result = client.wallet_toggle("0xabc123...")
            # Toggles the coin between governance and plain modes
        """
        return await self.bills_toggle(coin_name, info)

    async def wallet_split_coin(self, coin_name, amounts, target_puzzle_hashes=None):
        """Split a coin into multiple coins, depending on amounts"""
        payload = self._build_transaction_payload(
            {
                "coin_name": coin_name,
                "amounts": amounts,
                "target_puzzle_hashes": target_puzzle_hashes,
            }
        )
        return await self._process_transaction("/split_coin", payload)

    async def wallet_split(self, coin_name, amounts, target_puzzle_hashes=None):
        """
        Split a coin into multiple coins.

        This is a CLI wrapper for wallet_split_coin that converts XCH amounts to mojos.

        Args:
            coin_name: Name of the coin to split
            amounts: List of amounts in XCH (floats)
            target_puzzle_hashes: Optional list of target puzzle hashes for the resulting coins

        Returns:
            dict: Transaction response after signing, pushing, and confirming
        """
        # Convert XCH amounts to mojos
        amounts_in_mojos = [self._convert_number(amount, "MOJOS") for amount in amounts]
        return await self.wallet_split_coin(coin_name, amounts_in_mojos, target_puzzle_hashes)

    async def offer_make(
        self, xch_amount: float, byc_amount: float, ignore_coin_names: list[str] = None, expires_in_seconds=600
    ):
        """
        Create an offer to trade assets.


        """
        payload = self._build_transaction_payload(
            {
                "byc_amount": self._convert_number(byc_amount, "MCAT"),
                "xch_amount": self._convert_number(xch_amount, "MOJOS"),
                "ignore_coin_names": ignore_coin_names,
                "expires_in_seconds": expires_in_seconds,
            }
        )
        resp = await self._make_api_request("POST", "/make_offer", payload)
        return resp

    async def wallet_take_offer(self, offer_bech32: str):
        """
        Take an offer.

        Args:
            offer_bech32: The offer in bech32 format to take

        Returns:
            dict: Transaction response after signing, pushing, and confirming
        """
        payload = self._build_transaction_payload({"offer_bech32": offer_bech32})
        taker_bundle_json = await self._make_api_request("POST", "/take_offer", payload)
        # taker_offer = Offer.from_bech32(taker_bech32['offer'])
        taker_bundle = SpendBundle.from_json_dict(taker_bundle_json)
        signed_bundle = await self.sign_bundle(taker_bundle)
        taker_offer = Offer.from_spend_bundle(
            signed_bundle
        )  # Offer(taker_offer.requested_payments, signed_bundle, taker_offer.driver_dict)
        maker_offer = Offer.from_bech32(offer_bech32)
        offer = Offer.aggregate([maker_offer, taker_offer])
        log.debug("Full offer: %s", offer.summary())
        valid_bundle = offer.to_valid_spend()
        sig_response = await self.sign_and_push(valid_bundle, sign=False)
        signed_bundle: SpendBundle = SpendBundle.from_json_dict(sig_response["bundle"])
        await self.wait_for_confirmation(signed_bundle)
        return signed_bundle.to_json_dict()

    ### COLLATERAL VAULT ###
    async def vault_show(self):
        """
        Show information about the user's collateral vault.

        Displays comprehensive information about the user's vault including
        collateral amount, borrowed amount, health ratio, liquidation status,
        and other vault parameters.

        Returns:
            dict: Vault information containing:
                - vault_id: Unique identifier for the vault
                - collateral_amount: XCH collateral in mojos
                - borrowed_amount: BYC debt in mCAT units
                - is_healthy: Boolean indicating vault health
                - liquidation_ratio: Current liquidation ratio
                - stability_fee_rate: Current stability fee rate

        Example:
            vault_info = client.vault_show()
            # Returns: {"vault_id": "0x...", "collateral_amount": 10000000000000, ...}
        """
        payload = self._build_base_payload()
        return await self._make_api_request("POST", "/vault", payload)

    async def vault_deposit(self, amount):
        """
        Deposit XCH collateral into the vault.

        Adds XCH collateral to the user's vault, improving the collateral ratio
        and vault health. This allows for increased borrowing capacity.

        Args:
            amount (float): Amount of XCH to deposit as collateral

        Returns:
            dict: Transaction result with bundle and status information

        Example:
            result = client.vault_deposit(5.0)
            # Deposits 5 XCH as collateral into the vault
        """
        payload = self._build_transaction_payload({"amount": self._convert_number(amount, "MOJOS")})
        return await self._process_transaction("/vault/deposit", payload)

    async def vault_withdraw(self, amount):
        """
        Withdraw XCH collateral from the vault.

        Removes XCH collateral from the user's vault. This reduces the
        collateral ratio and may require repaying debt to maintain vault health.

        Args:
            amount (float): Amount of XCH collateral to withdraw

        Returns:
            dict: Transaction result with bundle and status information

        Example:
            result = client.vault_withdraw(2.0)
            # Withdraws 2 XCH collateral from the vault
        """
        payload = self._build_transaction_payload({"amount": self._convert_number(amount, "MOJOS")})
        return await self._process_transaction("/vault/withdraw", payload)

    async def vault_borrow(self, amount):
        """
        Borrow BYC stablecoin against vault collateral.

        Borrows BYC stablecoin against the XCH collateral in the vault.
        The amount that can be borrowed depends on the collateral ratio
        and current stability parameters.

        Args:
            amount (float): Amount of BYC to borrow

        Returns:
            dict: Transaction result with bundle and status information

        Example:
            result = client.vault_borrow(1000.0)
            # Borrows 1000 BYC against vault collateral
        """
        payload = self._build_transaction_payload({"amount": self._convert_number(amount, "MCAT")})
        return await self._process_transaction("/vault/borrow", payload)

    async def vault_repay(self, amount):
        """
        Repay BYC debt to the vault.

        Repays BYC debt to reduce the outstanding loan amount and improve
        the vault's collateral ratio and health status.

        Args:
            amount (float): Amount of BYC debt to repay

        Returns:
            dict: Transaction result with bundle and status information

        Example:
            result = client.vault_repay(500.0)
            # Repays 500 BYC of vault debt
        """
        payload = self._build_transaction_payload({"amount": self._convert_number(amount, "MCAT")})
        return await self._process_transaction("/vault/repay", payload)

    ### SAVINGS VAULT ###
    async def savings_show(self):
        """
        Show information about the user's savings vault.

        Displays information about BYC savings including total deposited amount,
        interest earned, and available withdrawal balance.

        Returns:
            dict: Savings information containing:
                - total_deposited: Total BYC deposited in mCAT units
                - interest_earned: Interest earned in mCAT units
                - available_to_withdraw: Amount available for withdrawal
                - interest_rate: Current interest rate

        Example:
            savings_info = client.savings_show()
            # Returns: {"total_deposited": 5000000, "interest_earned": 125000, ...}
        """
        payload = self._build_base_payload()
        return await self._make_api_request("POST", "/savings", payload)

    async def savings_deposit(self, amount, interest=None):
        payload = self._build_transaction_payload(
            {
                "amount": self._convert_number(amount, "MCAT"),
                "treasury_withdraw_amount": self._convert_number(interest, "MCAT"),
            }
        )
        return await self._process_transaction("/savings/deposit", payload)

    async def savings_withdraw(self, amount, interest=None):
        payload = self._build_transaction_payload(
            {
                "amount": self._convert_number(amount, "MCAT"),
                "treasury_withdraw_amount": self._convert_number(interest, "MCAT"),
            }
        )
        return await self._process_transaction("/savings/withdraw", payload)

    ### ANNOUNCERS ###
    async def announcer_show(
        self,
        approved=False,
        unapproved=False,
        valid=False,
        invalid=False,
        penalizable=False,
        non_penalizable=False,
        registered=False,
        unregistered=False,
        incl_spent=False,
    ):
        """List announcer coins with optional filters.

        Args:
            approved: Include only approved announcers.
            valid: Include only valid (not expired/invalidated) announcers.
            penalizable: Include announcers eligible for penalty.
            incl_spent: Include already spent coins in the results.

        Returns:
            A list of announcer coin records returned by the RPC service.
        """
        if (
            (approved and unapproved)
            or (valid and invalid)
            or (penalizable and non_penalizable)
            or (registered and unregistered)
        ):
            return []
        if not approved:
            if not unapproved:
                approved = None
            else:
                approved = False
        else:
            approved = True
        if not valid:
            if not invalid:
                valid = None
            else:
                valid = False
        else:
            valid = True
        if not penalizable:
            if not non_penalizable:
                penalizable = None
            else:
                penalizable = False
        else:
            penalizable = True
        if not registered:
            if not unregistered:
                registered = None
            else:
                registered = False
        else:
            registered = True

        payload = self._build_base_payload(
            approved=approved,
            valid=valid,
            penalizable=penalizable,
            registered=registered,
            include_spent_coins=incl_spent,
        )
        data = self._expect_list(await self._make_api_request("POST", "/announcer", payload), "/announcer")
        assert isinstance(data, list)
        return data

    async def announcer_launch(self, price):
        """Create and activate a new announcer with the given price.

        This constructs the appropriate payload, requests a spend bundle from
        the server, signs it locally, submits it, and waits for confirmation.

        Args:
            price: The initial price value to register for the announcer.

        Returns:
            The sign_and_push response, typically including the signed bundle.
        """
        log.info("Launching announcer...")
        payload = self._build_transaction_payload(
            {"operation": "launch", "args": {"price": self._convert_number(price, "PRICE")}}
        )
        log.info(f"Launching announcer with price: {price}")
        try:
            return await self._process_transaction("/announcers/launch/", payload)
        finally:
            log.info("Launching announcer successful.")

    async def announcer_configure(
        self,
        coin_name,
        make_approvable=False,
        deposit=None,
        min_deposit=None,
        inner_puzzle_hash=None,
        price=None,
        ttl=None,
        cancel_deactivation=False,
        deactivate=False,
    ):
        """Update configuration parameters for an existing announcer.

        If coin_name is not provided, the client will query for a single
        announcer and use its coin name; otherwise the provided coin is used.

        Args:
            coin_name: Announcer coin name (optional; auto-detected if unique).
            make_approvable: Toggle whether the announcer can be approved.
            deactivate: Deactivate the announcer. None to keep current approval status
            deposit: New deposit amount (raw integer units expected by server).
            min_deposit: New minimum deposit threshold (raw integer units).
            inner_puzzle_hash: New inner puzzle hash to set.
            price: New price value to set.
            ttl: New price time-to-live value.

        Returns:
            The transaction result from processing the configuration update.
        """

        assert not (cancel_deactivation and deactivate), (
            "Cannot both deactivate and cancel deactivation at the same time"
        )

        coin_name = await self._get_coin_name_if_needed(coin_name, "/announcer", "No announcer found")

        # Build args using helper methods for amount conversions
        args = {
            "make_approvable": make_approvable,
            "new_deposit": self._convert_number(deposit, "MOJOS"),
            "new_min_deposit": self._convert_number(min_deposit, "MOJOS"),
            "new_inner_puzzle_hash": inner_puzzle_hash,
            "new_price": self._convert_number(price, "PRICE"),
            "new_price_ttl": self._convert_number(ttl),
            "cancel_deactivation": cancel_deactivation,
            "deactivate": deactivate,
        }

        payload = self._build_transaction_payload({"operation": "configure", "args": args})
        return await self._process_transaction(f"/announcers/{coin_name}/", payload)

    async def announcer_register(self, coin_name=None, target_puzzle_hash=None):
        """Register an announcer coin for participation.

        If coin_name is omitted and there is exactly one eligible announcer,
        it will be used automatically; otherwise an explicit coin_name is required.
        """
        coin_name = await self._get_coin_name_if_needed(
            coin_name, "/announcer", "No valid announcer found", payload_extras={"approved": True, "valid": True}
        )

        payload = self._build_transaction_payload(
            {"operation": "register", "args": {"target_puzzle_hash": target_puzzle_hash}}
        )
        return await self._process_transaction(f"/announcers/{coin_name}/", payload)

    async def announcer_exit(self, coin_name):
        """Exit announcer. Turns announcers back to a standard XCH coin.

        If coin_name is not provided and exactly one announcer exists, it will
        be selected automatically; otherwise pass the specific coin name.
        """
        try:
            coin_name = await self._get_coin_name_if_needed(
                coin_name, "/announcer", "No unapproved announcer found", payload_extras={"approved": False}
            )
        except AssertionError as err:
            if "no unapproved announcer" in err.args[0].lower():
                raise ValueError("No unapproved Announcer found")
            raise
        payload = self._build_transaction_payload({"operation": "exit", "args": {}})
        return await self._process_transaction(f"/announcers/{coin_name}/", payload)

    async def announcer_update(self, price, coin_name=None, fee_coin=False):
        """Mutate an announcer by updating its price and optional fee coin attachment.

        If coin_name is omitted and exactly one announcer exists, it will be
        used automatically; otherwise specify which announcer to update.

        Args:
            price: New price value to set (integer units expected by server).
            coin_name: Optional announcer coin name to target.
            fee_coin: Whether to attach a fee coin for the update operation.
        """
        coin_name = await self._get_coin_name_if_needed(coin_name, "/announcer", "No announcer found")

        args = {
            "new_price": self._convert_number(price, "PRICE"),
            "attach_fee_coin": fee_coin,
        }
        payload = self._build_transaction_payload({"operation": "mutate", "args": args})
        return await self._process_transaction(f"/announcers/{coin_name}/", payload)

    ### UPKEEP ###
    async def upkeep_invariants(self, exports=False):
        """Fetch protocol invariants from the RPC server.

        Returns a static snapshot of invariant checks useful for diagnostics.
        """
        response = await self._make_api_request("GET", "/protocol/invariants")

        if not exports:
            return response

        print("export CIRCUIT_STATUTES_STRUCT=" + response["statutes_struct_serialized"])
        registry_constraints = [
            response["registry_maximum_rewards_per_interval"],
            response["registry_minimum_rewards_interval"],
        ]
        if "registry_maximum_rewards_interval" in response:
            registry_constraints.append(response["registry_maximum_rewards_interval"])
        print(f'export CIRCUIT_ANNOUNCER_REGISTRY_CONSTRAINTS="{",".join(str(x) for x in registry_constraints)}"')
        print("export CIRCUIT_GENESIS_COIN_NAME=" + response["genesis_coin_name"])
        print("export CIRCUIT_ANNOUNCER_REGISTRY_EVE_COIN_NAME=" + response["registry_eve_coin_name"])
        print("export CIRCUIT_APPROVED_MOD_HASHES=" + response["approval_mod_hashes_serialized"])

    async def upkeep_state(
        self, vaults=False, surplus_auctions=False, recharge_auctions=False, treasury=False, bills=False
    ):
        """Fetch protocol state sections with optional filtering.

        If no specific section flags are provided, the full state is returned.
        """
        # If no option is specified, whole state is returned by default
        if not (vaults or surplus_auctions or recharge_auctions or treasury or bills):
            vaults = True
            surplus_auctions = True
            recharge_auctions = True
            treasury = True
            bills = True

        payload = {
            "vaults": vaults,
            "surplus_auctions": surplus_auctions,
            "recharge_auctions": recharge_auctions,
            "treasury": treasury,
            "bills": bills,
        }
        data = await self._make_api_request("POST", "/protocol/state", payload)
        clean_data = {k: v for k, v in data.items() if v is not None}
        return clean_data

    ## RPC server ##
    async def upkeep_rpc_sync(self, live=False, blockstats=False):
        """Sync the RPC server with the blockchain.

        Default (no flags): syncs both live state and block stats.
        live=True:      sync live state only (coin tables, statutes cache).
        blockstats=True: sync block stats only (BlockStatsV2/DailyBlockStatsV2).
        """
        if live:
            return await self._make_api_request("POST", "/sync_chain_data")
        elif blockstats:
            return await self._make_api_request("POST", "/sync_block_stats")
        else:
            live_result = dict(await self._make_api_request("POST", "/sync_chain_data"))
            stats_result = dict(await self._make_api_request("POST", "/sync_block_stats"))
            if live_result.get("status") == "error":
                return live_result
            if stats_result.get("status") == "error":
                return stats_result
            combined_blocks = (live_result.get("blocks_synced") or 0) + (stats_result.get("blocks_synced") or 0)
            combined_ops = (live_result.get("blocks_with_ops") or 0) + (stats_result.get("blocks_with_ops") or 0)
            last_height = stats_result.get("last_height") or live_result.get("last_height")
            last_timestamp = stats_result.get("last_timestamp") or live_result.get("last_timestamp")
            return {
                "status": "done",
                "blocks_synced": combined_blocks,
                "blocks_with_ops": combined_ops,
                "last_height": last_height,
                "last_timestamp": last_timestamp,
            }

    async def upkeep_rpc_status(self):
        """Fetch the health/status of the RPC server."""
        return await self._make_api_request("GET", "/health")

    async def upkeep_rpc_version(self):
        """Return the RPC server version string."""
        return await self._make_api_request("GET", "/rpc/version")

    ## Announcer ##
    async def upkeep_announcers_list(
        self,
        coin_name=None,
        approved=False,
        unapproved=False,
        valid=False,
        invalid=False,
        penalizable=False,
        non_penalizable=False,
        registered=False,
        unregistered=False,
        incl_spent=False,
    ):
        """List announcers, optionally filtering and/or targeting a specific coin.

        Args:
            coin_name: Optional announcer coin name to show details for.
            approved: Filter by approved state.
            valid: Filter by validity state.
            penalizable: Filter by penalizable state.
            incl_spent: Include spent coins in the listing.
        """
        if (
            (approved and unapproved)
            or (valid and invalid)
            or (penalizable and non_penalizable)
            or (registered and unregistered)
        ):
            return []
        if not approved:
            if not unapproved:
                approved = None
            else:
                approved = False
        else:
            approved = True
        if not valid:
            if not invalid:
                valid = None
            else:
                valid = False
        else:
            valid = True
        if not penalizable:
            if not non_penalizable:
                penalizable = None
            else:
                penalizable = False
        else:
            penalizable = True
        if not registered:
            if not unregistered:
                registered = None
            else:
                registered = False
        else:
            registered = True

        if coin_name:
            payload = {
                "coin_name": coin_name,
                "approved": approved,
                "valid": valid,
                "penalizable": penalizable,
                "registered": registered,
                "include_spent_coins": incl_spent,
            }
            return await self._make_api_request("POST", f"/announcers/{coin_name}", payload)

        if approved == False:
            return []

        payload = {
            "approved": True,
            "valid": valid,
            "penalizable": penalizable,
            "registered": registered,
            "include_spent_coins": incl_spent,
        }
        return self._expect_list(await self._make_api_request("POST", "/announcers", payload), "/announcers")

    async def self_unlock(self):
        """Release the store lock."""
        self.store.unlock()

    async def upkeep_announcers_activate(self, coin_name=None, create_conditions=False, bill_coin_name=None, label=None):
        assert create_conditions or bill_coin_name is not None, "Must specify either -c or -b option"

        if create_conditions:
            assert bill_coin_name is None, "Cannot create custom conditions and implement bill at the same time"
            data = await self._make_api_request(
                "POST",
                f"/announcers/{coin_name}/",
                {
                    "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                    "operation": "govern",
                    "args": {"toggle_activation": True},
                    "fee_per_cost": self.fee_per_cost,
                },
            )
            if label:
                with self.store.lock():
                    self.store.set(f"proposals.values.{label}", data["announcements_to_vote_for"])
            return data
        else:
            if bill_coin_name is not None:
                if bill_coin_name.startswith("<") and bill_coin_name.endswith(">"):
                    label = bill_coin_name[1:-1]
                    bill_coin_name = self.store.get(f"proposals.propose.coins.{label}")

            bill_response_dict = await self._make_api_request(
                "POST",
                "/bills/implement",
                {
                    "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                    "coin_name": bill_coin_name,
                    "fee_per_cost": self.fee_per_cost,
                },
            )
            implement_bundle = bill_response_dict["bundle"]
            statutes_mutation_spend = bill_response_dict["statutes_mutation_spend"]
            govern_data = await self._make_api_request(
                "POST",
                f"/announcers/{coin_name}/",
                {
                    "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                    "operation": "govern",
                    "args": {
                        "toggle_activation": True,
                        "implement_bundle": implement_bundle,
                        "statutes_mutation_spend": statutes_mutation_spend,
                    },
                    "fee_per_cost": self.fee_per_cost,
                },
            )
            bundle = SpendBundle.from_json_dict(govern_data["bundle"])
            sig_response = await self.sign_and_push(bundle)
            signed_bundle: SpendBundle = SpendBundle.from_json_dict(sig_response["bundle"])
            await self.wait_for_confirmation(signed_bundle)
            return sig_response

    async def upkeep_announcers_deactivate(
        self, coin_name, create_conditions=False, bill_coin_name=None, penalty_bps=None
    ):
        """Deactivate announcer by bill. The bill's custom conditions fix the penalty (in BPS of deposit)."""
        assert create_conditions or bill_coin_name is not None, "Must specify either -c or -b option"

        if create_conditions:
            assert bill_coin_name is None, "Cannot create custom conditions and implement bill at the same time"
            penalty_bps = penalty_bps or 0
            print(f"Generating custom conditions for bill to deactivate announcer {coin_name} with penalty {penalty_bps} BPS")
            return await self._make_api_request(
                "POST",
                f"/announcers/{coin_name}/",
                {
                    "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                    "operation": "govern",
                    "args": {"toggle_activation": False, "penalty_bps": penalty_bps},
                    "fee_per_cost": self.fee_per_cost,
                },
            )
        else:
            print(f"Implementing bill {bill_coin_name} to deactivate announcer {coin_name}")
            bill_response_dict = await self._make_api_request(
                "POST",
                "/bills/implement",
                {
                    "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                    "coin_name": bill_coin_name,
                    "fee_per_cost": self.fee_per_cost,
                },
            )
            implement_bundle = bill_response_dict["bundle"]
            statutes_mutation_spend = bill_response_dict["statutes_mutation_spend"]
            govern_data = await self._make_api_request(
                "POST",
                f"/announcers/{coin_name}/",
                {
                    "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                    "operation": "govern",
                    "args": {
                        "toggle_activation": False,
                        # penalty is taken from bill. if given, backend checks it matches
                        "penalty_bps": penalty_bps,
                        "implement_bundle": implement_bundle,
                        "statutes_mutation_spend": statutes_mutation_spend,
                    },
                    "fee_per_cost": self.fee_per_cost,
                },
            )
            bundle = SpendBundle.from_json_dict(govern_data["bundle"])
            sig_response = await self.sign_and_push(bundle)
            signed_bundle: SpendBundle = SpendBundle.from_json_dict(sig_response["bundle"])
            await self.wait_for_confirmation(signed_bundle)
            return sig_response

    async def upkeep_announcers_penalize(self, coin_name=None):
        if coin_name is None:
            data = self._expect_list(
                await self._make_api_request("POST", "/announcers", {"penalizable": True}), "/announcers"
            )
            if len(data) == 0:
                return {"status": "failed", "error": "no penalizable announcer found"}
            coin_name = data[0]["name"]

        data = await self._make_api_request(
            "POST",
            f"/announcers/{coin_name}/",
            {
                "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                "operation": "penalize",
                "args": {},
                "fee_per_cost": self.fee_per_cost,
            },
        )
        bundle: SpendBundle = SpendBundle.from_json_dict(data)
        sig_response = await self.sign_and_push(bundle)
        signed_bundle: SpendBundle = SpendBundle.from_json_dict(sig_response["bundle"])
        await self.wait_for_confirmation(signed_bundle)
        return sig_response

    ## Bills ##
    async def upkeep_bills_list(
        self,
        exitable=None,
        empty=None,
        non_empty=None,
        vetoable=None,
        enacted=None,
        in_implementation_delay=None,
        implementable=None,
        lapsed=None,
        statute_index=None,
        bill=None,
        min_amount=None,
        incl_spent=False,
    ):
        """List governance bills with optional state filters.

        The filters correspond to server-side bill state predicates.
        """
        statutes_full_output = await self.statutes_list(full=True)
        statute_indices = statutes_full_output["statute_labels"]
        index = self._convert_statute_index(statute_index, statute_indices)

        payload = {
            "synthetic_pks": [],
            "exitable": exitable,
            "empty": empty,
            "non_empty": non_empty,
            "vetoable": vetoable,
            "enacted": enacted,
            "in_implementation_delay": in_implementation_delay,
            "implementable": implementable,
            "lapsed": lapsed,
            "statute_index": index,
            "bill": bill,
            "min_amount": self._convert_number(min_amount, "MCAT"),
            "include_spent_coins": incl_spent,
        }
        return self._expect_list(await self._make_api_request("POST", "/bills", payload), "/bills")

    ## Registry ##
    async def upkeep_registry_show(self):
        """Return the on-chain registry state."""
        return await self._make_api_request("POST", "/registry", {})

    async def upkeep_registry_reward(self, target_puzzle_hash=None, info=False):
        """Distribute rewards from the registry to a target puzzle hash.

        Args:
            target_puzzle_hash: Optional destination for excess rewards; if omitted the
                default server behavior is used.
            info: If True, request only informational output without submitting a tx.
        """
        payload = self._build_base_payload(target_puzzle_hash=target_puzzle_hash, info=info)
        if info:
            return await self._make_api_request("POST", "/registry/distribute_rewards", payload)
        return await self._process_transaction("/registry/distribute_rewards", payload)

    ## Recharge auction ##
    async def _resolve_auction_coin(self, coin_or_launcher_id, lister, kind):
        """Accept an auction's current coin name OR its (stable) launcher ID and
        return the current coin name to operate on.

        An auction keeps one launcher ID across its whole lifecycle, but its coin
        name changes on every spend (each bid mints a new coin). We look the given
        id up in the list endpoint: if it matches a launcher ID we map it to that
        auction's current coin; otherwise it is already a coin name and passes
        through unchanged.
        """
        target = coin_or_launcher_id.lower().removeprefix("0x")
        auctions = await lister()
        matches = [a for a in auctions if str(a.get("launcher_id", "")).lower().removeprefix("0x") == target]
        if len(matches) > 1:
            raise ValueError(
                f"Multiple {kind} auctions match launcher ID {coin_or_launcher_id}; pass the coin name instead"
            )
        if matches:
            return matches[0]["name"]
        return coin_or_launcher_id

    async def upkeep_recharge_list(self):
        """List all active recharge auctions."""
        return self._expect_list(await self._make_api_request("POST", "/recharge_auctions", {}), "/recharge_auctions")

    async def upkeep_recharge_launch(self, create_conditions=False, bill_coin_name=None):
        if create_conditions:
            assert bill_coin_name is None, "Cannot create custom conditions and implement bill at the same time"
            print("Generating custom conditions for bill to launch recharge auction coin")
            return await self._make_api_request(
                "POST",
                "/recharge_auctions/launch",
                {
                    "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                    "fee_per_cost": self.fee_per_cost,
                },
            )
        else:
            assert bill_coin_name is not None, "Must specify bill to implement when not creating custom conditions"
            print(f"Implementing bill {bill_coin_name} to launch recharge auction coin")
            bill_data = await self._make_api_request(
                "POST",
                "/bills/implement",
                {
                    "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                    "coin_name": bill_coin_name,
                    "fee_per_cost": self.fee_per_cost,
                },
            )
            print("Launching recharge coin")
            implement_bundle = SpendBundle.from_json_dict(bill_data)
            data = await self._make_api_request(
                "POST",
                "/recharge_auctions/launch",
                {
                    "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                    "implement_bundle": implement_bundle.to_json_dict(),
                    "fee_per_cost": self.fee_per_cost,
                },
            )
            bundle: SpendBundle = SpendBundle.from_json_dict(data["bundle"])
            sig_response = await self.sign_and_push(bundle)
            signed_bundle: SpendBundle = SpendBundle.from_json_dict(sig_response["bundle"])
            await self.wait_for_confirmation(signed_bundle)
            return sig_response

    async def upkeep_recharge_start(self, coin_name):
        """Start a recharge auction for the specified auction coin (name or launcher ID)."""
        coin_name = await self._resolve_auction_coin(coin_name, self.upkeep_recharge_list, "recharge")
        payload = self._build_transaction_payload({"operation": "start", "args": {}})
        return await self._process_transaction(f"/recharge_auctions/{coin_name}/", payload)

    async def upkeep_recharge_bid(
        self,
        coin_name,
        amount=None,
        crt=None,
        target_puzzle_hash=None,
        info=False,
    ):
        """Place a bid in a recharge auction.

        Args:
            coin_name: The recharge auction coin to bid on (current coin name or launcher ID).
            amount: Amount of BYC to bid (float; converted to mCAT units).
            crt: Optional CRT amount to include (float; converted to mCAT units).
            target_puzzle_hash: Optional target puzzle hash for proceeds.
            info: If True, return only informational data without broadcasting.
        """
        coin_name = await self._resolve_auction_coin(coin_name, self.upkeep_recharge_list, "recharge")
        args = {
            "byc_amount": self._convert_number(amount, "MCAT"),
            "crt_amount": self._convert_number(crt, "MCAT", round_up=True),
            "target_puzzle_hash": target_puzzle_hash,
            "info": info,
        }
        payload = self._build_transaction_payload({"operation": "bid", "args": args})

        if info:
            # For info requests, just make the API call without processing transaction
            return await self._make_api_request("POST", f"/recharge_auctions/{coin_name}/", payload)

        return await self._process_transaction(f"/recharge_auctions/{coin_name}/", payload)

    async def upkeep_recharge_settle(self, coin_name):
        """Settle a completed recharge auction (coin name or launcher ID), finalizing outcomes."""
        coin_name = await self._resolve_auction_coin(coin_name, self.upkeep_recharge_list, "recharge")
        payload = self._build_transaction_payload({"operation": "settle", "args": {}})
        return await self._process_transaction(f"/recharge_auctions/{coin_name}/", payload)

    ## Surplus auction ##
    async def upkeep_surplus_list(self):
        """List all active surplus auctions."""
        return self._expect_list(await self._make_api_request("POST", "/surplus_auctions", {}), "/surplus_auctions")

    async def upkeep_surplus_start(self):
        """Start a surplus auction cycle on the protocol."""
        payload = self._build_transaction_payload({})
        return await self._process_transaction("/surplus_auctions/start", payload)

    async def upkeep_surplus_bid(self, coin_name, amount=None, target_puzzle_hash=None, info=None):
        """Place a bid in a surplus auction.

        Args:
            coin_name: The surplus auction coin to bid on (current coin name or launcher ID).
            amount: Amount of CRT to bid (float; converted to mCAT units).
            target_puzzle_hash: Optional target puzzle hash for proceeds.
            info: If True, return only informational data without broadcasting.
        """
        if not info:
            assert amount is not None
        coin_name = await self._resolve_auction_coin(coin_name, self.upkeep_surplus_list, "surplus")

        args = {
            "amount": self._convert_number(amount, "MCAT"),
            "target_puzzle_hash": target_puzzle_hash,
            "info": info,
        }
        payload = self._build_transaction_payload({"operation": "bid", "args": args})

        if info:
            # For info requests, just make the API call without processing transaction
            return await self._make_api_request("POST", f"/surplus_auctions/{coin_name}/", payload)

        return await self._process_transaction(f"/surplus_auctions/{coin_name}/", payload)

    async def upkeep_surplus_settle(self, coin_name: str):
        """Settle a completed surplus auction (coin name or launcher ID), finalizing distribution."""
        coin_name = await self._resolve_auction_coin(coin_name, self.upkeep_surplus_list, "surplus")
        payload = self._build_transaction_payload({"operation": "settle", "args": {}})
        return await self._process_transaction(f"/surplus_auctions/{coin_name}/", payload)

    ## Treasury ##
    async def upkeep_treasury_show(self):
        """Return current treasury state and balances."""
        return await self._make_api_request("POST", "/treasury", {})

    async def upkeep_treasury_rebalance(self, info=False):
        """Rebalance treasury assets; optionally return only info.

        Args:
            info: If True, return whether rebalance can execute (no tx).
        """
        if info:
            treasury_data = await self._make_api_request("POST", "/treasury", {})
            return {"action_executable": treasury_data["can_rebalance"]}

        payload = self._build_transaction_payload({})
        sig_response = await self._process_transaction("/treasury/rebalance", payload)
        return sig_response

    async def upkeep_treasury_launch(
        self, successor_launcher_id=None, create_conditions=False, bill_coin_name=None, byc_coin_name=None, label=None
    ):
        if not successor_launcher_id:
            data = await self._make_api_request("POST", "/treasury", {})
            successor_launcher_id = data["treasury_coins"][0]["launcher_id"]
        else:
            successor_launcher_id = successor_launcher_id

        if create_conditions:
            assert bill_coin_name is None, "Cannot create custom conditions and implement bill at the same time"
            print(
                f"Generating custom conditions for bill to launch treasury coin with {successor_launcher_id} "
                f"as successor launcher ID"
            )
            data = await self._make_api_request(
                "POST",
                "/treasury/launch",
                {
                    "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                    "successor_launcher_id": successor_launcher_id,
                    "fee_per_cost": self.fee_per_cost,
                },
            )
            if label:
                log.debug("Storing treasury launch byc coin %s with label %s", data["coin_name"], label)
                with self.store.transaction() as store_data:
                    store_data[f"treasury.launch.coins.{label}"] = data["coin_name"]

            return data
        else:
            assert bill_coin_name is not None, "Must specify bill to implement when not creating custom conditions"
            assert byc_coin_name is not None, "Must specify byc coin name when implementing treasury launch bill"
            # Resolve label for bill_coin_name
            if bill_coin_name.startswith("<") and bill_coin_name.endswith(">"):
                bill_label = bill_coin_name[1:-1]
                bill_coin_name = self.store.get(f"proposals.propose.coins.{bill_label}")
            # Resolve label for byc_coin_name
            if byc_coin_name.startswith("<") and byc_coin_name.endswith(">"):
                byc_label = byc_coin_name[1:-1]
                byc_coin_name = self.store.get(f"treasury.launch.coins.{byc_label}")
            print(
                f"Implementing bill {bill_coin_name} to launch treasury coin with {successor_launcher_id} as "
                f"successor launcher ID and byc_coin_name {byc_coin_name}"
            )
            print("Launching treasury coin with successor launcher ID", successor_launcher_id)
            bill_data = await self._make_api_request(
                "POST",
                "/bills/implement",
                {
                    "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                    "coin_name": bill_coin_name,
                    "fee_per_cost": self.fee_per_cost,
                },
            )
            bundle_dict = bill_data["bundle"]
            implement_bundle = SpendBundle.from_json_dict(bundle_dict)

            launch_data = await self._make_api_request(
                "POST",
                "/treasury/launch",
                {
                    "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                    "coin_name": byc_coin_name,
                    "fee_per_cost": self.fee_per_cost,
                    "successor_launcher_id": None,
                    "ignore_coin_names": [x.name().hex() for x in implement_bundle.removals()],
                },
            )
            bundle_dict: SpendBundle = SpendBundle.from_json_dict(launch_data["bundle"])
            main_bundle = SpendBundle.aggregate([implement_bundle, bundle_dict])
            sig_response = await self.sign_and_push(main_bundle)
            signed_bundle: SpendBundle = SpendBundle.from_json_dict(sig_response["bundle"])
            await self.wait_for_confirmation(signed_bundle)
            return sig_response

    ## Savings ##
    @staticmethod
    def _is_savings_list_unsupported(response: Optional[httpx.Response]) -> bool:
        """True if the server predates the /savings/list endpoint (added in backend 5.1.0).

        An older backend has no /savings/list route, so FastAPI matches the request to
        /savings/{vault_operation} with vault_operation="list" and rejects our empty body
        with a 422 for fields that operation requires (amount, treasury_withdraw_amount).
        The real endpoint's body (SavingsListInput) has only optional fields, so a
        "missing field" 422 cannot come from it. 404/405 cover a server without the
        catch-all route.
        """
        if response is None:
            return False
        if response.status_code in (404, 405):
            return True
        if response.status_code != 422:
            return False
        try:
            detail = response.json().get("detail")
        except Exception:
            return False
        return isinstance(detail, list) and any(
            isinstance(d, dict) and d.get("type") == "missing" and list(d.get("loc", []))[:1] == ["body"]
            for d in detail
        )

    async def upkeep_savings_list(self, order_by=None, reverse=False, summary=False):
        try:
            data = await self._make_api_request("POST", "/savings/list", {})
        except APIError as e:
            if self._is_savings_list_unsupported(e.response):
                raise APIError(
                    f"The server at {self.base_url} does not support /savings/list yet. "
                    "`upkeep savings list` needs a backend running circuit 5.1.0 or later.",
                    e.response,
                ) from e
            raise
        vaults = self._expect_list(data, "/savings/list")
        if summary:
            return {
                "all_savings_vaults": {
                    "principal": sum(v["principal"] for v in vaults),
                    "accrued_interest": sum(v["accrued_interest"] for v in vaults),
                    "savings": sum(v["savings"] for v in vaults),
                    "vaults": len(vaults),
                }
            }
        # savings == principal + accrued interest; highest first for every key, -R flips it
        key = {
            "principal": lambda x: x["principal"],
            "accrued-interest": lambda x: x["accrued_interest"],
        }.get(order_by, lambda x: x["savings"])
        return sorted(vaults, key=key, reverse=not reverse)

    ## Vaults ##
    @staticmethod
    def _summarize_vaults(vaults):
        """Totals across vaults, split by the three states a vault can be in.

        The split is exhaustive and non-overlapping: the driver defines in_liquidation as
        "auction underway AND not in bad debt", and seized as "in liquidation or in bad debt",
        so every vault lands in exactly one of the three buckets and the subtotals add up.

        A seized vault reports its auction balances in the principal and stability_fees
        fields (see VaultInfoOutput). For principal that is the same quantity under another
        name: vault_keeper_start_auction.clsp sets byc_to_melt_balance = PRINCIPAL, so it is
        principal still outstanding and totalling it across buckets is apples to apples.

        Accrued fees is NOT one quantity across the buckets, which is why it is reported as
        "accrued fees" rather than "accrued stability fees":

          * not seized -- accrued stability fees only.
          * seized -- accrued stability fees PLUS the liquidation penalty, less the incentive
            carved out for whoever started the auction. byc_to_treasury_balance is
            max(0, total_fees - initiator_incentive), and total_fees is stability fees plus
            the penalty (vault.clib calculate-total-fees).

        Debt is the vault's full debt, the same figure `vaults list` reports per vault, so the
        summary reconciles with it. For a seized vault that includes initiator_incentive_balance
        on top of principal and accrued fees, so principal + accrued_fees == debt holds in the
        not_seized bucket only; elsewhere the difference is the initiator's incentive.
        """

        def totals(subset):
            return {
                "vaults": len(subset),
                "collateral": sum(v["collateral"] for v in subset),
                "debt": sum(v["debt"] for v in subset),
                "principal": sum(v["principal"] for v in subset),
                "accrued_fees": sum(v["stability_fees"] for v in subset),
            }

        return {
            "all_vaults": totals(vaults),
            "not_seized": totals([v for v in vaults if not v["seized"]]),
            "in_liquidation": totals([v for v in vaults if v["in_liquidation"]]),
            "in_bad_debt": totals([v for v in vaults if v["in_bad_debt"]]),
        }

    async def upkeep_vaults_list(
        self,
        coin_name=None,
        transferable_stability_fees=False,
        liquidatable=False,
        startable=False,
        restartable=False,
        in_liquidation=False,
        biddable=False,
        in_bad_debt=False,
        seized=False,
        not_seized=False,
        nearing_liquidation=False,
        collateral=False,
        debt=False,
        order_by=None,
        reverse=False,
        summary=False,
    ):
        if not seized:
            if not not_seized:
                seized = None
            else:
                seized = False
        else:
            seized = True
        if not nearing_liquidation:
            nearing_liquidation = None
        if not transferable_stability_fees:
            transferable_stability_fees = None
        if not liquidatable:
            liquidatable = None
        if not startable:
            startable = None
        if not restartable:
            restartable = None
        if not in_liquidation:
            in_liquidation = None
        if not biddable:
            biddable = None
        if not in_bad_debt:
            in_bad_debt = None

        filters = {
            "transferable_sf": transferable_stability_fees,
            "liquidatable": liquidatable,
            "startable": startable,
            "restartable": restartable,
            "in_liquidation": in_liquidation,
            "biddable": biddable,
            "in_bad_debt": in_bad_debt,
            "seized": seized,
            "nearing_liquidation": nearing_liquidation,
        }
        if coin_name:
            # single vault → a dict (or None)
            vault = await self._make_api_request("POST", f"/vaults/{coin_name}/", filters)
            if summary:
                return self._summarize_vaults([vault] if vault else [])
            return vault

        # /vaults always returns a list; validate before iterating/sorting
        vaults = self._expect_list(await self._make_api_request("POST", "/vaults", filters), "/vaults")
        # client-side filters, applied on top of any server-side filters above
        if collateral:
            vaults = [v for v in vaults if v["collateral"] > 0]
        if debt:
            vaults = [v for v in vaults if v["debt"] > 0]
        if summary:
            # summarises whatever the filters above selected; ordering is irrelevant to sums
            return self._summarize_vaults(vaults)
        # collateral_ratio comes back as a float, or as the string "inf"/"-inf"/"nan" (JSON can't
        # carry those floats) -- a debt-free vault is "inf". Coerce to a number so mixed values sort.
        def _cr(v):
            r = v["collateral_ratio"]
            r = float(r) if isinstance(r, str) else r
            return r if r == r else float("inf")  # NaN -> treat as infinite (debt-free-like)

        # Pick the sort key and its default direction (desc = highest first) from -o/--order-by
        # or, failing that, the active filters. -R/--reverse then flips that direction.
        if order_by == "collateral-ratio":
            key, desc = _cr, False
        elif order_by == "debt":
            key, desc = (lambda x: x["debt"]), True
        elif order_by == "collateral":
            key, desc = (lambda x: x["collateral"]), True
        elif transferable_stability_fees:
            key, desc = (lambda x: x["stability_fees_to_transfer"]), True
        elif nearing_liquidation:
            key, desc = _cr, False
        elif seized or liquidatable or startable or in_liquidation or biddable or restartable or in_bad_debt:
            key, desc = (lambda x: x["debt"]), True
        else:
            key, desc = (lambda x: x["collateral"]), True
        return sorted(vaults, key=key, reverse=(desc != reverse))

    async def upkeep_vaults_transfer(self, coin_name=None):
        if not coin_name:
            vaults = self._expect_list(
                await self._make_api_request("POST", "/vaults", {"seized": False}), "/vaults"
            )
            coin_name = max(vaults, key=lambda x: x["stability_fees_to_transfer"])["name"]

        data = await self._make_api_request(
            "POST",
            "/vaults/transfer_stability_fees",
            {
                "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                "vault_name": coin_name,
                "fee_per_cost": self.fee_per_cost,
            },
        )
        bundle: SpendBundle = SpendBundle.from_json_dict(data["bundle"])
        sig_response = await self.sign_and_push(bundle)
        signed_bundle: SpendBundle = SpendBundle.from_json_dict(sig_response["bundle"])
        await self.wait_for_confirmation(signed_bundle)
        return sig_response

    async def upkeep_vaults_liquidate(self, coin_name, target_puzzle_hash=None):
        data = await self._make_api_request(
            "POST",
            "/vaults/start_auction",
            {
                "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                "vault_name": coin_name,
                "initiator_puzzle_hash": target_puzzle_hash,
                "fee_per_cost": self.fee_per_cost,
            },
        )
        bundle: SpendBundle = SpendBundle.from_json_dict(data)
        sig_response = await self.sign_and_push(bundle, tx_type="vault_liquidation")
        signed_bundle: SpendBundle = SpendBundle.from_json_dict(sig_response["bundle"])
        await self.wait_for_confirmation(signed_bundle)
        return sig_response

    async def upkeep_vaults_bid(
        self, coin_name, amount=None, max_bid_price=None, info=False, ignore_coin_names: list[str] = None
    ):
        """
        Args:
            info: If True, return info about the prospective toggle without sending a tx.
        """
        if info:
            # For info requests, just make the API call without processing transaction
            if amount is None:
                data = await self._make_api_request("POST", f"/vaults/{coin_name}/", {})
                owed_to_initiator = data.get("initiator_incentive_balance") or 0
                amount = data["debt_owed_to_vault"] + owed_to_initiator

            payload = self._build_base_payload(
                vault_name=coin_name,
                amount=self._convert_number(amount, "MCAT"),
                info=info,
            )
            return await self._make_api_request("POST", "/vaults/bid_auction", payload)

        keeper_puzzle_hash = puzzle_hash_for_synthetic_public_key(self.synthetic_public_keys[0]).hex()

        data = await self._make_api_request(
            "POST",
            "/vaults/bid_auction",
            {
                "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                "vault_name": coin_name,
                "amount": self._convert_number(amount, "MCAT"),
                "max_bid_price": self._convert_number(max_bid_price, "PRICE"),
                "target_puzzle_hash": keeper_puzzle_hash,
                "info": info,
                "fee_per_cost": self.fee_per_cost,
                "ignore_coin_names": ignore_coin_names if ignore_coin_names else [],
            },
        )
        bundle: SpendBundle = SpendBundle.from_json_dict(data)
        sig_response = await self.sign_and_push(bundle, tx_type="vault_bid")
        signed_bundle: SpendBundle = SpendBundle.from_json_dict(sig_response["bundle"])
        await self.wait_for_confirmation(signed_bundle)
        return sig_response

    async def upkeep_vaults_recover(self, coin_name, ignore_coin_names=None):
        data = await self._make_api_request(
            "POST",
            "/vaults/recover_bad_debt",
            {
                "synthetic_pks": [key.to_bytes().hex() for key in self.synthetic_public_keys],
                "vault_name": coin_name,
                "fee_per_cost": self.fee_per_cost,
                "ignore_coin_names": ignore_coin_names,
            },
        )
        bundle: SpendBundle = SpendBundle.from_json_dict(data)
        sig_response = await self.sign_and_push(bundle, tx_type="vault_bad_debt_recovery")
        signed_bundle: SpendBundle = SpendBundle.from_json_dict(sig_response["bundle"])
        await self.wait_for_confirmation(signed_bundle)
        return sig_response

    ### BILLS ###
    async def bills_list(
        self,
        exitable=None,
        empty=None,
        non_empty=None,
        vetoable=None,
        enacted=None,
        in_implementation_delay=None,
        implementable=None,
        lapsed=None,
        statute_index=None,
        bill=None,
        min_amount=None,
        incl_spent=False,
    ):
        """List governance bills with optional state filters.

        Mirrors upkeep_bills_list but uses base payload helper.
        """
        statutes_full_output = await self.statutes_list(full=True)
        statute_indices = statutes_full_output["statute_labels"]
        index = self._convert_statute_index(statute_index, statute_indices)

        payload = self._build_base_payload(
            exitable=exitable,
            empty=empty,
            non_empty=non_empty,
            vetoable=vetoable,
            enacted=enacted,
            in_implementation_delay=in_implementation_delay,
            implementable=implementable,
            lapsed=lapsed,
            statute_index=index,
            bill=bill,
            min_amount=self._convert_number(min_amount, "MCAT"),
            include_spent_coins=incl_spent,
        )
        response = self._expect_list(await self._make_api_request("POST", "/bills", payload), "/bills")
        for bill in response:
            if "amount" in bill:
                bill["crt_amount"] = bill.pop("amount")
        return response

    async def bills_toggle(self, coin_name, info=False):
        """Toggle a CRT coin between plain and governance modes.

        Args:
            coin_name: The CRT coin to toggle.
            info: If True, return info about the prospective toggle without sending a tx.
        """
        if info:
            # For info requests, just make the API call without processing transaction
            payload = self._build_base_payload(coin_name=coin_name, info=info)
            return await self._make_api_request("POST", "/coins/toggle_governance", payload)

        # For actual toggle operations, process as transaction
        payload = self._build_transaction_payload({"coin_name": coin_name, "info": info})
        response_data = await self._make_api_request("POST", "/coins/toggle_governance", payload)

        # Extract bundle and error handling info
        bundle = SpendBundle.from_json_dict(response_data["bundle"])
        error_handling_info = response_data.get("error_handling_info")

        # Sign and push transaction
        sig_response = await self.sign_and_push(bundle, error_handling_info)

        # Wait for confirmation
        signed_bundle = SpendBundle.from_json_dict(sig_response["bundle"])
        await self.wait_for_confirmation(signed_bundle)

        return sig_response

    async def bills_reset(self, coin_name):
        """Reset a bill on a governance coin back to empty state."""
        # Select lapsed coin if no coin name provided
        if not coin_name:
            payload = self._build_base_payload(include_spent_coins=False, lapsed=True)
            data = self._expect_list(await self._make_api_request("POST", "/bills", payload), "/bills")
            assert len(data) > 0, (
                "No lapsed bills to reset found. To reset a non-lapsed bill, please specify the coin name"
            )
            coin_name = data[0]["name"]

        # Process as transaction
        payload = self._build_transaction_payload({"coin_name": coin_name})
        return await self._process_transaction("/bills/reset", payload)

    async def bills_propose(
        self,
        index: int | str,
        value: str = None,
        coin_name: str = None,
        force: bool = False,
        proposal_threshold: int = None,
        veto_interval: int = None,
        implementation_delay: int = None,
        max_delta: int = None,
        label=None,
    ):
        statutes_full_output = await self.statutes_list(full=True)
        statute_indices = statutes_full_output["statute_labels"]
        index = self._convert_statute_index(index, statute_indices)
        threshold_amount_to_propose = self._convert_number(proposal_threshold, "MCAT")

        # Verify Statutes
        if not force:
            expected_statutes = statutes_full_output["full_implemented_statutes"]  # TODO: account for pending proposals
            if not verify_statutes(
                statute_indices,
                expected_statutes,
                index,
                value,
                threshold_amount_to_propose,
                veto_interval,
                implementation_delay,
                max_delta,
            ):
                raise ValueError("Statutes verification failed. To force proposal specify -f option")

        # Get coin name if not provided, pick a suitable governance coin
        if coin_name is None:
            statute_name = statute_indices[index][0]
            current_threshold_amount_to_propose = statutes_full_output["full_implemented_statutes"][statute_name][
                "threshold_amount_to_propose"
            ]
            payload = self._build_base_payload(
                include_spent_coins=False, empty=True, min_amount=current_threshold_amount_to_propose + 1
            )
            data = self._expect_list(await self._make_api_request("POST", "/bills", payload), "/bills")
            if not data:
                raise ValueError("No governance coin with empty bill and amount in excess of proposal threshold found")
            coin_name = data[0]["name"]

        if value is not None:
            if value.startswith("<") and value.endswith(">"):
                # this is a labelled value
                value_label = value[1:-1]
                value = self.store.get(f"proposals.values.{value_label}")
            if value.lower().startswith("0x"):
                value = value[2:]
        # Process as transaction
        payload = self._build_transaction_payload(
            {
                "coin_name": coin_name,
                "statute_index": index,
                "value": value,
                "value_is_program": False,
                "threshold_amount_to_propose": threshold_amount_to_propose,
                "veto_interval": self._convert_number(veto_interval),
                "implementation_delay": self._convert_number(implementation_delay),
                "max_delta": self._convert_number(max_delta),
            }
        )
        tx_result = await self._process_transaction("/bills/propose", payload)
        bundle = SpendBundle.from_json_dict(tx_result["bundle"])
        new_proposal_coin: Coin
        for coin in bundle.additions():
            if coin.parent_coin_info == bytes.fromhex(coin_name):
                new_proposal_coin = coin
                break
        else:
            raise Exception("New proposal coin not found in returned bundle")
        if label:
            log.debug("Storing proposal coin %s with label %s", new_proposal_coin.name(), label)
            with self.store.transaction() as data:
                data[f"proposals.propose.coins.{label}"] = new_proposal_coin.name().hex()
        return tx_result

    async def bills_implement(self, coin_name=None):
        if coin_name is None:
            payload = self._build_base_payload(include_spent_coins=False, implementable=True)
            data: list = self._expect_list(await self._make_api_request("POST", "/bills", payload), "/bills")

            if coin_name:
                coins = [coin for coin in data if coin["name"] == coin_name]
            else:
                if not data:
                    raise ValueError("No implementable bills found")
                coins = sorted(data, key=lambda x: x["status"]["implementable_in"])
                assert coins[0]["status"]["implementable_in"] <= 0, "No implementable bill found"
                coin_name = coins[0]["name"]
        else:
            if coin_name.startswith("<") and coin_name.endswith(">"):
                label = coin_name[1:-1]
                coin_name = self.store.get(f"proposals.propose.coins.{label}")

        # Process as transaction
        payload = self._build_transaction_payload({"coin_name": coin_name})
        return await self._process_transaction("/bills/implement", payload)

    ### ORACLE ###
    async def oracle_show(self):
        """Return current oracle state and parameters from the RPC server."""
        return await self._make_api_request("POST", "/oracle", {})

    async def oracle_update(self, info=False):
        """Update on-chain oracle data.

        If info is True, returns informational output from the server about a
        potential update without broadcasting a transaction. Otherwise, builds,
        signs, submits, and waits for confirmation of the update transaction.
        """
        if info:
            # For info requests, just make the API call without processing transaction
            payload = self._build_base_payload(info=info)
            return await self._make_api_request("POST", "/oracle/update", payload)

        # For actual updates, process as transaction
        payload = self._build_transaction_payload({"info": info})
        return await self._process_transaction("/oracle/update", payload)

    ### STATUTES ###
    async def statutes_list(self, full=False):
        """List protocol statutes.

        Args:
            full: If True, return the full set of statute definitions and metadata.
        """
        return await self._get_statutes_cached(full=full)

    async def statutes_update(self, info=False):
        """Update protocol statutes on-chain.

        If info is True, fetch informational data about a potential update
        (no transaction). Otherwise, create, sign, and submit the update
        transaction and wait for confirmation.
        """
        if info:
            # For info requests, just make the API call without processing transaction
            return await self._make_api_request("POST", "/statutes/info", {})

        # For actual updates, process as transaction
        payload = self._build_transaction_payload({})
        return await self._process_transaction("/statutes/update", payload)

    async def statutes_announce(self):
        """Publish a statutes announcement transaction.

        Creates, signs, and submits the announce transaction which may be
        required after a statutes update, then waits for confirmation.
        """
        payload = self._build_transaction_payload({})
        return await self._process_transaction("/statutes/announce", payload)

    async def close(self):
        """Close the HTTP client with proper logging."""
        if hasattr(self, "client"):
            await self.client.aclose()
            log.info("HTTP client closed")
