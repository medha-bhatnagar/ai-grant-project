-- One-time MariaDB setup for investigator profiles. On the VM:
--   sudo mysql < Database/mariadb_profiles.sql
-- Then put the same password in .env as MARIADB_PASSWORD. The app creates the table itself at startup
-- (backend/profiles.py); it's also here so the team can see it and make it by hand.
USE affiliation;

CREATE TABLE IF NOT EXISTS investigator_profiles (
  id INT AUTO_INCREMENT PRIMARY KEY,
  login_id VARCHAR(100) NOT NULL UNIQUE,
  app_user_id INT,
  display_name VARCHAR(200),
  full_name VARCHAR(200),
  email VARCHAR(200),
  phone VARCHAR(50),
  orcid VARCHAR(30),
  era_commons_id VARCHAR(50),
  organization VARCHAR(50),
  organization_other VARCHAR(200),
  department VARCHAR(200),
  title VARCHAR(200),
  appointment VARCHAR(20),
  education_json TEXT,
  research_security_training_date DATE,
  sciencv_biosketch VARCHAR(5),
  active TINYINT NOT NULL DEFAULT 1,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- The app's own login. It can only touch this one table, not the rest of affiliation.
CREATE USER IF NOT EXISTS 'grant_app'@'localhost' IDENTIFIED BY 'CHANGE-ME';
CREATE USER IF NOT EXISTS 'grant_app'@'127.0.0.1' IDENTIFIED BY 'CHANGE-ME';
GRANT SELECT, INSERT, UPDATE ON affiliation.investigator_profiles TO 'grant_app'@'localhost';
GRANT SELECT, INSERT, UPDATE ON affiliation.investigator_profiles TO 'grant_app'@'127.0.0.1';
FLUSH PRIVILEGES;
