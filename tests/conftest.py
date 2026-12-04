# (C) Copyright IBM Corp. 2026.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""
Pytest configuration for all tests.
"""
import os
import sys
import pathlib

# Ensure project root is in sys.path
PROJECT_ROOT = pathlib.Path(__file__).parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest

# Set default test environment variables so Settings() initializes without error
DEFAULT_ENV = {
    "OPENPAGES_BASE_URL": "https://openpages.test.example.com",
    "OPENPAGES_AUTHENTICATION_TYPE": "basic",
    "OPENPAGES_USERNAME": "test_user",
    "OPENPAGES_PASSWORD": "test_password",
    "ENVIRONMENT": "test",
}

for k, v in DEFAULT_ENV.items():
    os.environ.setdefault(k, v)


@pytest.fixture(autouse=True)
def restore_default_test_env():
    """Ensure baseline test environment variables are restored around each test."""
    yield
    for k, v in DEFAULT_ENV.items():
        if k not in os.environ:
            os.environ[k] = v
