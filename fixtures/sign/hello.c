/* SPDX-License-Identifier: Apache-2.0 */
/* The binary that self-test-sign.yml signs with a throwaway self-signed identity. */
#include <stdio.h>

int main(void) {
  puts("ci-workflows signing fixture");
  return 0;
}
