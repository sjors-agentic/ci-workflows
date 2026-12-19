// Cognitive complexity above the base's limit of 15 (off in Biome's own defaults).
export function grade(a: number, b: number, c: number): number {
  let total = 0;
  for (let i = 0; i < a; i++) {
    if (i % 2 === 0) {
      for (let j = 0; j < b; j++) {
        if (j % 3 === 0) {
          while (total < c) {
            if (total % 5 === 0 && i > j) {
              total += 2;
            } else if (total % 7 === 0 || j > i) {
              total += 3;
            } else {
              total += 1;
            }
          }
        }
      }
    }
  }
  return total;
}
