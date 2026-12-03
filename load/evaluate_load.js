import http from "k6/http";
import { check } from "k6";

export const options = {
  stages: [
    { duration: "10s", target: 20 },
    { duration: "30s", target: 50 },
    { duration: "10s", target: 0 },
  ],
};

const BASE_URL = __ENV.BASE_URL || "http://localhost:8080";
const SDK_KEY = __ENV.SDK_KEY;

if (!SDK_KEY) {
  throw new Error("SDK_KEY environment variable is required");
}

const CITIES = ["Pune", "Mumbai", "Bengaluru", "Delhi"];
const PLANS = ["free", "pro", "enterprise"];

export default function () {
  const userId = `user-${__VU}-${__ITER % 1000}`;
  const payload = JSON.stringify({
    key: userId,
    attributes: {
      city: CITIES[__ITER % CITIES.length],
      plan: PLANS[__ITER % PLANS.length],
      age: 20 + (__ITER % 30),
    },
  });

  const res = http.post(`${BASE_URL}/evaluate`, payload, {
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${SDK_KEY}`,
    },
  });

  check(res, {
    "status is 200": (r) => r.status === 200,
  });
}
