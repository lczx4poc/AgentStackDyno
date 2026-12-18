-- v2.6 任务集夹具：orders 表（幂等，可重复执行）
DROP TABLE IF EXISTS orders;
CREATE TABLE orders (
  id serial PRIMARY KEY,
  product_id int NOT NULL REFERENCES products(id),
  qty int NOT NULL,
  amount numeric(12,2) NOT NULL,
  month text NOT NULL
);
INSERT INTO orders (product_id, qty, amount, month) VALUES
(1,2,658.00,'2026-07'),(3,5,497.50,'2026-07'),(5,1,16499.00,'2026-07'),
(4,3,747.00,'2026-07'),(2,1,1899.00,'2026-07'),
(1,4,1316.00,'2026-08'),(3,2,199.00,'2026-08'),(4,2,498.00,'2026-08'),
(5,1,16499.00,'2026-08'),(2,2,3798.00,'2026-08'),
(1,1,329.00,'2026-09'),(3,10,995.00,'2026-09'),(4,1,249.00,'2026-09'),
(5,1,16499.00,'2026-09'),(2,1,1899.00,'2026-09'),(1,6,1974.00,'2026-09'),
(3,4,398.00,'2026-09'),(4,5,1245.00,'2026-09'),(2,3,5697.00,'2026-09'),
(1,2,658.00,'2026-09');
GRANT SELECT ON orders TO agent_ro;
